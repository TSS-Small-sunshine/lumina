"""资料库数据模型：Document / Chunk / SearchHit（纯值对象，跨层传值）。

设计约定：

* 三个模型都是 pydantic 冻结模型：检索结果要跨线程交给 UI（Qt 主线程），值对象不会被
  就地改写，也不会出现「读到一半被上游改掉」的竞态；
* ``Document.id`` 由**路径**派生（同一份文件重复入库只更新、不新增），
  ``Document.sha256`` 是**正文**哈希（判断「内容变了才重建索引」用），两者不要混用；
* ``SearchHit.score`` 越大越相关（:mod:`core.library.index` 把 bm25 取反，统一成「越大越好」）；
  ``SearchHit.snippet`` 是带省略号的原文片段，**不是** FTS5 的 ``snippet()`` 输出——
  索引列是按字切分的检索形态，直接展示会变成「资 料 库」（详见 index 模块的取舍说明）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["Chunk", "DocKind", "Document", "SearchHit"]


class DocKind(StrEnum):
    """资料类型（取值与文件后缀一一对应，``UNKNOWN`` 表示认不出）。"""

    TEXT = "txt"
    MARKDOWN = "md"
    HTML = "html"
    PDF = "pdf"
    DOCX = "docx"
    PPTX = "pptx"
    UNKNOWN = "unknown"

    @classmethod
    def coerce(cls, value: object) -> DocKind:
        """把任意值收成一个成员：认不出的一律 ``UNKNOWN``（不抛错，方便读库/读配置）。

        Args:
            value: 枚举成员、后缀（``".PDF"``）或类型名（``"pdf"``）。

        Returns:
            对应的 :class:`DocKind`；空值与未知值都是 ``UNKNOWN``。
        """
        if isinstance(value, cls):
            return value
        text = str(value or "").strip().lower().lstrip(".")
        try:
            return cls(text)
        except ValueError:
            return cls.UNKNOWN


class Document(BaseModel):
    """资料库里的一份资料（磁盘文件的元数据快照）。

    Attributes:
        id: 稳定标识，由文件绝对路径哈希派生（同路径重复入库 = 更新）。
        path: 文件绝对路径（入库时定下来，之后文件挪走也还能显示出处）。
        title: 展示标题，默认取文件名（不含后缀）。
        kind: 资料类型，见 :class:`DocKind`。
        char_count: 纯文本的字符数（切块前的正文长度，UI 用来判断「有没有解析出东西」）。
        added_at: 入库时间（UTC；落库为 ISO 8601 字符串）。
        sha256: 正文 SHA-256（十六进制），去重与「内容变没变」的判据。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    title: str = Field(min_length=1)
    kind: DocKind = DocKind.UNKNOWN
    char_count: int = Field(default=0, ge=0)
    added_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    sha256: str = ""

    @field_validator("kind", mode="before")
    @classmethod
    def _coerce_kind(cls, value: object) -> DocKind:
        """直接从 sqlite 读出来的字符串也能通过校验。"""
        return DocKind.coerce(value)


class Chunk(BaseModel):
    """一份资料切出来的一个检索块（RAG 的召回单位，也是引用的落点）。

    Attributes:
        id: 块标识，形如 ``doc-1a2b3c4d5e6f:0003``（文档 id + 序号，天然有序）。
        doc_id: 所属资料的 :attr:`Document.id`。
        seq: 文档内序号（0 起，与正文顺序一致）。
        text: 块正文（已按中文标点切分，默认 ≤ 500 字，见 :mod:`core.library.chunking`）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    doc_id: str = Field(min_length=1)
    seq: int = Field(ge=0)
    text: str = Field(min_length=1)


class SearchHit(BaseModel):
    """一次检索命中的一段资料。

    Attributes:
        chunk: 命中的块。
        score: 相关度（越大越相关；bm25 取反，UI 直接倒序展示即可）。
        snippet: 带省略号的原文片段（已从检索形态还原成可读文本）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    chunk: Chunk
    score: float = 0.0
    snippet: str = ""

