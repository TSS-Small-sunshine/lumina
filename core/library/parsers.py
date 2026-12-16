"""资料解析：txt / md / html 走标准库，pdf / docx / pptx 走**可选**依赖。

依赖策略（本任务硬约束：不改 ``pyproject.toml``）：

* ``pypdf`` / ``python-docx`` / ``python-pptx`` **不在**项目依赖里，所以每个格式
  用 :func:`importlib.util.find_spec` 先探测，缺就抛 :class:`MissingParserError`，
  消息里带可执行的安装命令（``uv add pypdf``）；
* **绝不静默返回空文本**：空文本会让「解析成功」的假象一路传到索引层，最后表现为
  「资料在库里但搜不到」，比明确报错难排查得多；
* 装了依赖也不用改这里：探测到就 import，解析出来的仍是纯文本（索引层与 UI 无关）。

编码：``.txt`` / ``.md`` 先按 UTF-8（含 BOM）解，失败再按 GB18030（中文 Windows
记事本的老默认码），最后才 ``errors="replace"`` 兜底——宁可个别字变成 ``�``，
也不要因为一处乱码整份资料解析失败。

HTML 去标签用标准库 :class:`html.parser.HTMLParser`（不引入 bs4）：跳过
``script/style/noscript/template``，块级标签与 ``<br>`` 断行，``convert_charrefs=True``
负责 ``&nbsp;`` / ``&amp;`` 这类实体的还原。
"""

from __future__ import annotations

import importlib
import importlib.util
import re
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Final

from core.library.models import DocKind

if TYPE_CHECKING:
    from types import ModuleType

__all__ = [
    "MissingParserError",
    "ParseError",
    "SUPPORTED_SUFFIXES",
    "UnsupportedFormatError",
    "decode_text",
    "detect_kind",
    "html_to_text",
    "parse_file",
]

#: 后缀 → 资料类型（一张表定死「支持哪些格式」，UI 的格式提示也从这里来）。
SUFFIX_KINDS: Final[dict[str, DocKind]] = {
    ".txt": DocKind.TEXT,
    ".text": DocKind.TEXT,
    ".md": DocKind.MARKDOWN,
    ".markdown": DocKind.MARKDOWN,
    ".html": DocKind.HTML,
    ".htm": DocKind.HTML,
    ".pdf": DocKind.PDF,
    ".docx": DocKind.DOCX,
    ".pptx": DocKind.PPTX,
}
#: 支持的后缀（排序后展示，``LibraryPage`` 的空状态提示直接用它拼）。
SUPPORTED_SUFFIXES: Final = tuple(sorted(SUFFIX_KINDS))

#: 可选依赖：格式 → (import 名, pip 包名)。
_OPTIONAL_MODULES: Final[dict[DocKind, tuple[str, str]]] = {
    DocKind.PDF: ("pypdf", "pypdf"),
    DocKind.DOCX: ("docx", "python-docx"),
    DocKind.PPTX: ("pptx", "python-pptx"),
}

#: 块级标签：遇到就断行（否则整页 HTML 会被挤成一行）。
_BLOCK_TAGS: Final = frozenset(
    {
        "address",
        "article",
        "blockquote",
        "br",
        "caption",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
#: 整段跳过的标签（脚本/样式的文本不是正文，进索引只会污染召回）。
_SKIP_TAGS: Final = frozenset({"script", "style", "noscript", "template", "svg"})


class ParseError(RuntimeError):
    """资料解析失败的统一异常（消息可直接展示给用户）。"""


class MissingParserError(ParseError):
    """缺少可选解析依赖（pypdf / python-docx / python-pptx）。

    单独成类是为了让 UI 能把「装个依赖就能解决」和「文件本身坏了」分开提示。
    """


class UnsupportedFormatError(ParseError, ValueError):
    """文件后缀不在 :data:`SUPPORTED_SUFFIXES` 里。"""


def detect_kind(path: Path | str) -> DocKind:
    """按后缀判断资料类型（只认列表里的，其余 ``UNKNOWN``）。

    Args:
        path: 文件路径或文件名。

    Returns:
        资料类型；后缀不认识时是 :attr:`DocKind.UNKNOWN`（不抛错）。
    """
    suffix = Path(str(path)).suffix.lower()
    return SUFFIX_KINDS.get(suffix, DocKind.UNKNOWN)


def _module_available(module: str) -> bool:
    """可选依赖是否装好（单测 monkeypatch 这个函数，不用真装依赖）。

    Args:
        module: import 名（如 ``"pypdf"``）。

    Returns:
        ``True`` 表示能 import。
    """
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _require_module(module: str, kind: DocKind, package: str) -> ModuleType:
    """import 可选依赖；缺失时抛带安装提示的 :class:`MissingParserError`。

    Args:
        module: import 名。
        kind: 资料类型（拼错误消息用）。
        package: pip 包名（提示用户装哪个）。

    Returns:
        已导入的模块对象。

    Raises:
        MissingParserError: 依赖缺失或导入失败（消息含安装命令）。
    """
    hint = f"缺少可选依赖 {package}，装好后即可解析 {kind.value.upper()}。安装：uv add {package}（或 pip install {package}）"
    if not _module_available(module):
        raise MissingParserError(hint)
    try:
        return importlib.import_module(module)
    except ImportError as err:
        raise MissingParserError(f"{hint}（导入失败：{err}）") from err


def decode_text(data: bytes) -> str:
    """按「UTF-8 → GB18030 → 替换非法字节」的顺序解码文本文件。

    Args:
        data: 文件原始字节（可带 UTF-8 BOM）。

    Returns:
        解码后的文本；三种都失败时不抛错，用 ``errors="replace"`` 兜底。
    """
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


class _HtmlTextExtractor(HTMLParser):
    """把 HTML 拽成纯文本：跳脚本样式、块级断行、实体还原。"""

    __slots__ = ("_parts", "_skip_depth")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    @property
    def text(self) -> str:
        """收集到的文本（未做空白规整）。"""
        return "".join(self._parts)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self._parts.append(data)


def _clean_text(text: str) -> str:
    """解析后的统一规整：换行归一、去行首尾空白、压连续空行（与切块层口径一致）。

    Args:
        text: 任一解析器吐出的原始文本。

    Returns:
        规整后的文本（可能为空串）。
    """
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    unified = unified.replace("\u3000", " ").replace("\xa0", " ")
    lines = [line.strip() for line in unified.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def html_to_text(html: str) -> str:
    """把 HTML 片段/整页换成纯文本正文（离线、无第三方库）。

    Args:
        html: HTML 原文（编码已在调用方处理完，这里是 ``str``）。

    Returns:
        去标签后的正文；标签不闭合也不会抛错。
    """
    parser = _HtmlTextExtractor()
    parser.feed(html or "")
    parser.close()
    return _clean_text(parser.text)


def _read_plain(path: Path) -> str:
    """txt / md：按编码猜测读全文。

    Args:
        path: 文件路径。

    Returns:
        解码后的文本。
    """
    return decode_text(path.read_bytes())


def _read_html(path: Path) -> str:
    """html：解码后去标签取正文（保留 ``<title>`` 之外的可见文字）。

    Args:
        path: 文件路径。

    Returns:
        正文纯文本。
    """
    return html_to_text(decode_text(path.read_bytes()))


def _read_pdf(path: Path) -> str:
    """pdf：按页抽文字（``pypdf``，可选依赖）。

    Args:
        path: 文件路径。

    Returns:
        各页文本按换行拼接。

    Raises:
        MissingParserError: 没装 ``pypdf``。
        ParseError: 文件损坏 / 需要密码 / 读取失败。
    """
    module, package = _OPTIONAL_MODULES[DocKind.PDF]
    pypdf = _require_module(module, DocKind.PDF, package)
    try:
        reader = pypdf.PdfReader(str(path))
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception as err:  # noqa: BLE001 - 加密 PDF 解密失败一律按解析失败处理
                raise ParseError(f"PDF 已加密，无法解析：{path.name}") from err
        pages = [page.extract_text() or "" for page in reader.pages]
    except ParseError:
        raise
    except Exception as err:  # noqa: BLE001 - 第三方库异常种类不可枚举，统一包成 ParseError
        raise ParseError(f"PDF 解析失败（{path.name}）：{err}") from err
    return "\n".join(pages)


def _read_docx(path: Path) -> str:
    """docx：段落 + 表格逐行取文字（``python-docx``，可选依赖）。

    Args:
        path: 文件路径。

    Returns:
        段落与表格行按换行拼接。

    Raises:
        MissingParserError: 没装 ``python-docx``。
        ParseError: 文件损坏 / 读取失败。
    """
    module, package = _OPTIONAL_MODULES[DocKind.DOCX]
    docx = _require_module(module, DocKind.DOCX, package)
    try:
        document = docx.Document(str(path))
        parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                line = " ".join(cell for cell in cells if cell)
                if line:
                    parts.append(line)
    except Exception as err:  # noqa: BLE001 - 第三方库异常种类不可枚举，统一包成 ParseError
        raise ParseError(f"Word 解析失败（{path.name}）：{err}") from err
    return "\n".join(parts)


def _read_pptx(path: Path) -> str:
    """pptx：逐页取文本框与表格（``python-pptx``，可选依赖）。

    Args:
        path: 文件路径。

    Returns:
        所有页的文字按换行拼接（不加页码标记，避免污染检索）。

    Raises:
        MissingParserError: 没装 ``python-pptx``。
        ParseError: 文件损坏 / 读取失败。
    """
    module, package = _OPTIONAL_MODULES[DocKind.PPTX]
    pptx = _require_module(module, DocKind.PPTX, package)
    try:
        presentation = pptx.Presentation(str(path))
        parts: list[str] = []
        for slide in presentation.slides:
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    text = shape.text_frame.text.strip()
                    if text:
                        parts.append(text)
                if getattr(shape, "has_table", False):
                    for row in shape.table.rows:
                        cells = [cell.text.strip() for cell in row.cells]
                        line = " ".join(cell for cell in cells if cell)
                        if line:
                            parts.append(line)
    except Exception as err:  # noqa: BLE001 - 第三方库异常种类不可枚举，统一包成 ParseError
        raise ParseError(f"PPT 解析失败（{path.name}）：{err}") from err
    return "\n".join(parts)


#: 类型 → 解析函数。新增格式 = 这张表加一行 + :data:`SUFFIX_KINDS` 加一行。
_PARSERS: Final[dict[DocKind, Callable[[Path], str]]] = {
    DocKind.TEXT: _read_plain,
    DocKind.MARKDOWN: _read_plain,
    DocKind.HTML: _read_html,
    DocKind.PDF: _read_pdf,
    DocKind.DOCX: _read_docx,
    DocKind.PPTX: _read_pptx,
}


def parse_file(path: Path | str) -> str:
    """解析一份资料，返回可直接切块的纯文本。

    Args:
        path: 文件路径（后缀决定走哪个解析器）。

    Returns:
        规整后的正文（换行归一、去行首尾空白、压连续空行）。

    Raises:
        ParseError: 文件不存在 / 是目录 / 解析结果为空（扫描件、空白文档）。
        MissingParserError: 该格式的可选依赖没装。
        UnsupportedFormatError: 后缀不在支持清单里。
    """
    target = Path(str(path))
    if not target.is_file():
        raise ParseError(f"资料不存在或不是文件：{target}")
    kind = detect_kind(target)
    reader = _PARSERS.get(kind)
    if reader is None:
        supported = " / ".join(suffix.lstrip(".").upper() for suffix in SUPPORTED_SUFFIXES)
        suffix_hint = target.suffix or "（无后缀）"
        raise UnsupportedFormatError(
            f"不支持的资料格式「{suffix_hint}」：{target.name}；支持 {supported}"
        )
    text = _clean_text(reader(target))
    if not text:
        raise ParseError(f"解析结果为空：{target.name}（可能是扫描件 / 空文档 / 加密文件）")
    return text

