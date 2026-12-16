"""资料库内核：解析 → 切块 → sqlite/FTS5 索引 → 关键词检索（纯 core，无 UI）。

分层（谁只依赖谁）：

* :mod:`core.library.parsers`：文件 → 纯文本（pdf/docx/pptx 走可选依赖，缺了报错）；
* :mod:`core.library.chunking`：纯文本 → 检索块（中文按句切、块间重叠）；
* :mod:`core.library.index`：块 → sqlite/FTS5，检索带 snippet（中文逐字切分兜底）；
  另提供**可选**的向量召回（``chunk_vectors`` 表 + 余弦相似度，补不补向量由调用方决定）；
* :mod:`core.library.models`：跨层传值的数据模型（pydantic 冻结对象）。

入库与检索全在本地完成，**不联网**：资料问答的在线部分在 :mod:`core.ai`。
"""

from __future__ import annotations

from core.library.chunking import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_OVERLAP,
    chunk_text,
    normalize_text,
)
from core.library.index import (
    DEFAULT_DB_PATH,
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    LibraryError,
    LibraryIndex,
    cosine_similarity,
    default_db_path,
    make_snippet,
)
from core.library.models import Chunk, DocKind, Document, SearchHit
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

__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_DB_PATH",
    "DEFAULT_OVERLAP",
    "DEFAULT_SEARCH_LIMIT",
    "MAX_SEARCH_LIMIT",
    "SUPPORTED_SUFFIXES",
    "Chunk",
    "DocKind",
    "Document",
    "LibraryError",
    "LibraryIndex",
    "MissingParserError",
    "ParseError",
    "SearchHit",
    "UnsupportedFormatError",
    "chunk_text",
    "cosine_similarity",
    "decode_text",
    "default_db_path",
    "detect_kind",
    "html_to_text",
    "make_snippet",
    "normalize_text",
    "parse_file",
]

