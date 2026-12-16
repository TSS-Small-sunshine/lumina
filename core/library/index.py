"""资料库索引：sqlite3 + FTS5 全文检索（本地、零网络、可离线）。

## 中文检索的取舍（重要）

SQLite 的 ``unicode61`` 分词器把**一整串汉字当成一个 token**（CJK 字符在它眼里是
字母数字），所以 ``"资料库"`` 只能整串命中，搜 ``"资料"`` 搜不到——这对中文资料库
不可接受。本模块的做法是：

* **索引侧**把 CJK 连续串逐字加空格（``"资料库内核"`` → ``"资 料 库 内 核"``），ASCII
  单词保持原样；标点交给 unicode61 当分隔符丢掉；
* **查询侧**做同样切分：CJK 连续串用**短语**（``"资 料 库"``，要求相邻）保证精度，
  多个词之间先 ``AND``；**零命中时自动退到 ``OR``** 再搜一次（长问题里总有几个词
  资料里没有，硬 AND 会全盘落空）；
* bm25 打分排序，取反成「越大越相关」；``snippet`` 用**原文**现场截，不用 FTS5 的
  ``snippet()``——那是对切分后的检索列做的，展示出来会是「资 料 库」。

代价：中文查询没法用 FTS5 的词干/前缀能力（中文本来也没有），且短语匹配比整串 token
更严格——所以才有 OR 兜底。

## 向量检索（可选）

``chunk_vectors`` 表 + :meth:`LibraryIndex.search_vector` 提供余弦相似度召回，
:meth:`LibraryIndex.upsert_embeddings` 负责写入。**入库默认不调 embedding**：那会把
「离线可用的资料库」变成「必须联网」，所以补向量是调用方的显式选择（``core.ai.rag``
在「AI 已启用 + 库里确有向量」时才走这条路，失败自动退回关键词）。

## 其它约定

* 连接可注入（``conn=sqlite3.connect(":memory:")``），单测完全不落盘；默认库路径是
  ``userdata/library.db``（便携模式，``.gitignore`` 已忽略 ``userdata/``）；
* 写操作都包在事务里（``with conn:``），文档与块要么一起进、要么都不进；
* ``check_same_thread=False``：UI 线程与后台线程都会读，sqlite3 自己的锁足够，
  本模块不承诺多线程并发写（写只在「入库/删除」这条串行路径上发生）。
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import sqlite3
from array import array
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from core.library.chunking import DEFAULT_CHUNK_SIZE, DEFAULT_OVERLAP, chunk_text, normalize_text
from core.library.models import Chunk, DocKind, Document, SearchHit
from core.library.parsers import ParseError, detect_kind, parse_file

LOGGER = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_DB_PATH",
    "DEFAULT_SEARCH_LIMIT",
    "MAX_SEARCH_LIMIT",
    "SCHEMA_VERSION",
    "LibraryError",
    "LibraryIndex",
    "cosine_similarity",
    "default_db_path",
    "make_snippet",
]

#: 仓库根（``core/library/index.py`` 往上三级）：默认库路径相对它定位。
REPO_ROOT: Final = Path(__file__).resolve().parents[2]
#: 默认库文件（``userdata/`` 是运行期数据，不进版本库）。
DEFAULT_DB_PATH: Final = REPO_ROOT / "userdata" / "library.db"
#: 默认召回条数（RAG 一次喂 5 段≈2500 字，够用且不撑爆上下文）。
DEFAULT_SEARCH_LIMIT: Final = 5
#: 单次召回上限（防止 UI 传个 10000 把内存打满）。
MAX_SEARCH_LIMIT: Final = 50
#: 片段窗口半径（前后各这么多字，超出加省略号）。
SNIPPET_RADIUS: Final = 36
#: 表结构版本（``PRAGMA user_version``，将来迁移用；2 = 增加 chunk_vectors）。
SCHEMA_VERSION: Final = 2

#: 建库 DDL：``documents`` 存元数据，``chunks`` 存切块，``chunks_fts`` 是全文索引。
#: FTS 表只存「切分后的检索形态」，原文在 ``chunks.text``，两者用 ``chunk_id`` 关联。
_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    char_count INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    sha256 TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    doc_id UNINDEXED,
    text,
    tokenize = 'unicode61'
);
CREATE TABLE IF NOT EXISTS chunk_vectors (
    chunk_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vectors_doc ON chunk_vectors(doc_id);
"""

#: 检索 SQL：bm25 取反成「越大越相关」，再按相关度倒序。
_SQL_SEARCH: Final = """
SELECT chunks.id AS id,
       chunks.doc_id AS doc_id,
       chunks.seq AS seq,
       chunks.text AS text,
       -bm25(chunks_fts) AS score
FROM chunks_fts
JOIN chunks ON chunks.id = chunks_fts.chunk_id
WHERE chunks_fts MATCH ?
ORDER BY score DESC
LIMIT ?
"""

#: CJK 连续串（含扩展 A / 兼容区 / 假名）：这些字在 unicode61 里会被当成一个 token。
_CJK_RUN: Final = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff]+")
#: 检索词只保留 CJK 连续串与 ASCII 单词（标点一律当分隔符，和 unicode61 口径一致）。
_RUN: Final = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff]+|[0-9A-Za-z_]+"
)


class LibraryError(RuntimeError):
    """资料库层统一异常（建库失败 / 检索失败；消息可直接展示）。"""


def default_db_path() -> Path:
    """默认库文件路径（``userdata/library.db``）。

    Returns:
        绝对路径；文件不一定存在（首次入库时创建）。
    """
    return DEFAULT_DB_PATH


def _document_id(path: Path) -> str:
    """由文件绝对路径派生稳定文档 id（同路径重复入库 = 更新，不新增）。

    Args:
        path: 文件路径。

    Returns:
        形如 ``doc-1a2b3c4d5e6f`` 的标识（Windows 上路径大小写不敏感，先 normcase）。
    """
    key = os.path.normcase(os.path.abspath(str(path)))
    return "doc-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _is_cjk(char: str) -> bool:
    """单个字符是否属于 CJK（汉字/假名），决定要不要逐字切分。

    Args:
        char: 单个字符。

    Returns:
        ``True`` 表示 CJK 字符。
    """
    code = ord(char)
    return (
        (0x3400 <= code <= 0x4DBF)  # 扩展 A
        or (0x4E00 <= code <= 0x9FFF)  # 基本区
        or (0xF900 <= code <= 0xFAFF)  # 兼容区
        or (0x3040 <= code <= 0x30FF)  # 假名
    )


def _fts_document(text: str) -> str:
    """把原文转成 FTS5 的**索引形态**：CJK 逐字分空格，ASCII 单词原样。

    Args:
        text: 原文。

    Returns:
        形如 ``"Python 库 内 核"`` 的检索文本（存进 ``chunks_fts.text``）。
    """

    def replace(match: re.Match[str]) -> str:
        run = match.group(0)
        return " ".join(run) if _is_cjk(run[0]) else run

    return _RUN.sub(replace, text)


def _split_runs(query: str) -> list[tuple[str, str]]:
    """把查询切成 ``(类型, 文本)`` 段，类型取 ``cjk`` / ``word``。

    Args:
        query: 用户输入（可中英混排、带标点）。

    Returns:
        按出现顺序的段列表；纯标点查询返回空列表。
    """
    return [
        ("cjk" if _is_cjk(match.group(0)[0]) else "word", match.group(0))
        for match in _RUN.finditer(query)
    ]


def _build_match(query: str, *, require_all: bool) -> tuple[str, tuple[str, ...]]:
    """把查询编译成 FTS5 的 MATCH 表达式。

    Args:
        query: 用户输入。
        require_all: ``True`` 生成 AND 表达式（精度优先），``False`` 生成 OR（召回优先）。

    Returns:
        ``(MATCH 表达式, 片段高亮用的词表)``；查询里没有可检索词时表达式为空串。
    """
    terms: list[str] = []
    phrases: list[str] = []
    for kind, run in _split_runs(query):
        if kind == "cjk":
            terms.extend(run)
            # 短语：要求这些字在索引里相邻，等价于「整串出现」。
            phrases.append('"' + " ".join(run) + '"')
        else:
            terms.append(run)
            phrases.append(f'"{run}"')
    if not phrases:
        return "", ()
    joiner = " AND " if require_all else " OR "
    return joiner.join(phrases), tuple(terms)


def _query_bigrams(query: str) -> tuple[str, ...]:
    """取查询里 CJK 段的两字组合（bigram），作为单字兜底的相关性闸门。

    单字 OR 召回太脏（命中一个字就返回）；要求至少命中一个「相邻两字」
    既保住长问句的召回，又能挡住「只沾一个边」的无关块。
    """
    grams: list[str] = []
    for kind, run in _split_runs(query):
        if kind != "cjk" or len(run) < 2:
            continue
        for i in range(len(run) - 1):
            gram = run[i : i + 2]
            if gram not in grams:
                grams.append(gram)
    return tuple(grams)


def _passes_bigram_gate(text: str, bigrams: Sequence[str], terms: Sequence[str]) -> bool:
    """兜底候选是否真的相关：命中任一二字组合；没有二字组合时要求命中某个词。"""
    lowered = text.lower()
    if bigrams:
        return any(gram in lowered for gram in bigrams)
    return any(term.lower() in lowered for term in terms if term)


def _build_terms_match(terms: Sequence[str], *, max_terms: int = 48) -> str:
    """把词表编译成「单字/单词 OR」的兜底 MATCH 表达式。

    为什么需要：中文长问句（如「鲁菜的特点是什么」）整体是一个连贯 CJK 段，
    按短语匹配要求逐字相邻，索引里几乎不可能整句出现 → 前面两级都零命中。
    退到单字 OR 后只要命中其中几个字就能召回，再由 bm25 排序，召回优先。
    """
    picked: list[str] = []
    for term in terms:
        if not term or term in picked:
            continue
        picked.append(term)
        if len(picked) >= max_terms:
            break
    if not picked:
        return ""
    return " OR ".join('"' + term.replace('"', '') + '"' for term in picked)


def make_snippet(text: str, terms: Sequence[str], *, radius: int = SNIPPET_RADIUS) -> str:
    """从原文里截一段带省略号的片段（围绕最早出现的检索词）。

    Args:
        text: 块原文（不是切分后的检索形态）。
        terms: 检索词（CJK 单字 / ASCII 单词）。
        radius: 词前保留字数；词后保留 ``radius * 2`` 字。

    Returns:
        单行片段；一个词都没命中时截开头一段（保证 UI 总有内容可显示）。
    """
    flat = re.sub(r"\s+", " ", text).strip()
    if not flat:
        return ""
    lowered = flat.lower()
    position = -1
    for term in terms:
        found = lowered.find(term.lower())
        if found >= 0 and (position < 0 or found < position):
            position = found
    if position < 0:
        head = flat[: radius * 2]
        return head + ("…" if len(flat) > len(head) else "")
    start = max(0, position - radius)
    end = min(len(flat), position + radius * 2)
    snippet = flat[start:end]
    if start > 0:
        snippet = "…" + snippet
    if end < len(flat):
        snippet = snippet + "…"
    return snippet

def _pack_vector(values: Sequence[float]) -> bytes:
    """把向量打包成 BLOB（float32 小端，8 字节/维 → 1536 维约 6 KB）。

    Args:
        values: 浮点列表。

    Returns:
        可直接存 sqlite BLOB 的字节串。
    """
    return array("f", [float(value) for value in values]).tobytes()


def _unpack_vector(blob: bytes, dim: int) -> list[float]:
    """把 BLOB 还原成浮点列表（维度对不上返回空列表，由调用方跳过）。

    Args:
        blob: :func:`_pack_vector` 写进去的字节串。
        dim: 写入时记录的维度。

    Returns:
        浮点列表；``blob`` 长度与 ``dim`` 不匹配时返回空列表。
    """
    if dim <= 0 or len(blob) != dim * array("f").itemsize:
        return []
    values = array("f")
    values.frombytes(blob)
    return [float(value) for value in values]


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """余弦相似度（长度不同或全零向量返回 0.0，不抛错）。

    为什么不用 numpy：依赖表里没有，而一次查询最多算几百条向量，纯 Python 足够；
    真要上十万条再换向量库，接口不用动。

    Args:
        left: 查询向量。
        right: 已入库的块向量。

    Returns:
        ``[-1, 1]`` 的相似度；任一向量为零向量时返回 ``0.0``。
    """
    if len(left) != len(right) or not left:
        return 0.0
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for a, b in zip(left, right, strict=False):
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0.0 or right_norm <= 0.0:
        return 0.0
    return dot / (math.sqrt(left_norm) * math.sqrt(right_norm))


class LibraryIndex:
    """资料库：资料元数据 + 切块 + FTS5 全文索引（一个类就是全部入口）。

    典型用法::

        with LibraryIndex() as index:
            index.add_document("资料/中国饮食文化.md")
            for hit in index.search("鲁菜的特点", limit=3):
                print(hit.score, hit.snippet)

    ``conn`` 注入时用调用方的连接（单测传 ``sqlite3.connect(":memory:")``），
    此时 :meth:`close` **不会**关它——谁开谁关。
    """

    __slots__ = ("_conn", "_owns_conn", "_path")

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """打开（或接到已打开的）资料库并保证表结构就绪。

        Args:
            db_path: 库文件路径；``":memory:"`` 也是合法值。``conn`` 给定时忽略。
            conn: 注入的 sqlite3 连接（测试用 ``:memory:``，或调用方复用连接）。

        Raises:
            LibraryError: 目录建不出来 / 打开失败 / 当前 sqlite3 没编译 FTS5。
        """
        self._owns_conn = conn is None
        if conn is not None:
            self._conn: sqlite3.Connection = conn
            self._path: Path | None = None
        else:
            target = Path(db_path) if db_path is not None else default_db_path()
            self._path = target
            if str(target) != ":memory:":
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                except OSError as err:
                    raise LibraryError(f"资料库目录创建失败：{target.parent}（{err}）") from err
            try:
                self._conn = sqlite3.connect(str(target), check_same_thread=False)
            except sqlite3.Error as err:
                raise LibraryError(f"资料库打开失败：{target}（{err}）") from err
        try:
            self._ensure_schema()
        except LibraryError:
            self._close_conn()
            raise

    @property
    def db_path(self) -> Path | None:
        """库文件路径（注入连接时为 ``None``，UI 用它显示「库在哪」）。"""
        return self._path

    @property
    def connection(self) -> sqlite3.Connection:
        """底层连接（只读用途；写请走本类的方法，保证事务与索引同步）。"""
        return self._conn

    def _ensure_schema(self) -> None:
        """建表 + 建 FTS5 索引 + 记版本；FTS5 不可用时给出可读错误。

        Raises:
            LibraryError: sqlite3 没编译 FTS5，或建表失败。
        """
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.executescript(_SCHEMA)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.commit()
        except sqlite3.OperationalError as err:
            if "fts5" in str(err).lower():
                raise LibraryError(
                    "当前 Python 的 sqlite3 没有编译 FTS5，无法建立全文索引："
                    "请换用带 FTS5 的 Python（python.org 官方安装包默认带）"
                ) from err
            raise LibraryError(f"资料库初始化失败：{err}") from err

    def add_document(
        self,
        path: Path | str,
        *,
        title: str | None = None,
        text: str | None = None,
        kind: DocKind | str | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        overlap: int = DEFAULT_OVERLAP,
    ) -> Document:
        """解析（或直接用给定正文）→ 切块 → 入库；同路径重复入库是**更新**。

        Args:
            path: 文件路径（决定文档 id 与类型）。
            title: 展示标题；缺省用文件名（不含后缀）。
            text: 已解析好的正文（给了就不再读文件，测试/导入既有文本用）。
            kind: 资料类型；缺省按后缀推断。
            chunk_size: 切块长度。
            overlap: 块间重叠字数。

        Returns:
            入库后的 :class:`Document`（``added_at`` 是本次入库时间）。

        Raises:
            ParseError: 文件缺失 / 解析失败 / 正文为空。
            MissingParserError: 该格式的可选依赖没装。
            UnsupportedFormatError: 后缀不在支持清单里。
            LibraryError: 写库失败。
        """
        target = Path(str(path))
        raw = text if text is not None else parse_file(target)
        normalized = normalize_text(raw)
        if not normalized:
            raise ParseError(f"正文为空，无法入库：{target.name or target}")
        doc_kind = DocKind.coerce(kind) if kind is not None else detect_kind(target)
        name = (title or target.stem or target.name or "未命名资料").strip()
        document = Document(
            id=_document_id(target),
            path=os.path.abspath(str(target)),
            title=name,
            kind=doc_kind,
            char_count=len(normalized),
            added_at=datetime.now(UTC),
            sha256=hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
        )
        chunks = [
            Chunk(id=f"{document.id}:{seq:04d}", doc_id=document.id, seq=seq, text=piece)
            for seq, piece in enumerate(chunk_text(normalized, size=chunk_size, overlap=overlap))
        ]
        try:
            with self._conn:
                self._delete_rows(document.id)
                existing = self._conn.execute(
                    "SELECT id FROM documents WHERE path = ?", (document.path,)
                ).fetchone()
                if existing is not None and existing["id"] != document.id:
                    self._delete_rows(str(existing["id"]))
                self._conn.execute(
                    "INSERT INTO documents (id, path, title, kind, char_count, added_at, sha256)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        document.id,
                        document.path,
                        document.title,
                        document.kind.value,
                        document.char_count,
                        document.added_at.isoformat(),
                        document.sha256,
                    ),
                )
                self._conn.executemany(
                    "INSERT INTO chunks (id, doc_id, seq, text) VALUES (?, ?, ?, ?)",
                    [(chunk.id, chunk.doc_id, chunk.seq, chunk.text) for chunk in chunks],
                )
                self._conn.executemany(
                    "INSERT INTO chunks_fts (chunk_id, doc_id, text) VALUES (?, ?, ?)",
                    [(chunk.id, chunk.doc_id, _fts_document(chunk.text)) for chunk in chunks],
                )
        except sqlite3.Error as err:
            raise LibraryError(f"资料入库失败：{document.title}（{err}）") from err
        return document

    def remove_document(self, doc_id_or_path: str | Path) -> bool:
        """按文档 id 或路径删除一份资料（连带切块与索引）。

        Args:
            doc_id_or_path: :attr:`Document.id`（``doc-...``）或文件路径。

        Returns:
            ``True`` 表示确实删掉了一份资料；找不到返回 ``False``（不抛错，UI 可幂等调）。

        Raises:
            LibraryError: 写库失败。
        """
        key = str(doc_id_or_path).strip()
        if not key:
            return False
        try:
            with self._conn:
                row = self._conn.execute("SELECT id FROM documents WHERE id = ?", (key,)).fetchone()
                if row is None:
                    absolute = os.path.abspath(key)
                    row = self._conn.execute(
                        "SELECT id FROM documents WHERE path = ?", (absolute,)
                    ).fetchone()
                if row is None:
                    return False
                self._delete_rows(str(row["id"]))
        except sqlite3.Error as err:
            raise LibraryError(f"删除资料失败：{key}（{err}）") from err
        return True

    def list_documents(self) -> list[Document]:
        """列出全部资料（入库时间倒序，UI 的列表直接绑定）。

        Returns:
            :class:`Document` 列表；空库返回空列表。

        Raises:
            LibraryError: 读库失败。
        """
        try:
            rows = self._conn.execute(
                "SELECT id, path, title, kind, char_count, added_at, sha256"
                " FROM documents ORDER BY added_at DESC, title ASC"
            ).fetchall()
        except sqlite3.Error as err:
            raise LibraryError(f"读取资料列表失败：{err}") from err
        return [self._row_to_document(row) for row in rows]

    def get_document(self, doc_id: str) -> Document | None:
        """按 id 取一份资料（找不到返回 ``None``）。

        Args:
            doc_id: :attr:`Document.id`。

        Returns:
            :class:`Document` 或 ``None``。
        """
        row = self._conn.execute(
            "SELECT id, path, title, kind, char_count, added_at, sha256"
            " FROM documents WHERE id = ?",
            (str(doc_id).strip(),),
        ).fetchone()
        return self._row_to_document(row) if row is not None else None

    def count_chunks(self, doc_id: str | None = None) -> int:
        """数切块数量（``doc_id`` 为空时数全库）。

        Args:
            doc_id: 限定某份资料；``None`` 表示全库。

        Returns:
            块数（空库/空资料为 0）。
        """
        if doc_id is None:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM chunks WHERE doc_id = ?", (str(doc_id),)
            ).fetchone()
        return int(row["n"]) if row is not None else 0

    def search(self, query: str, limit: int = DEFAULT_SEARCH_LIMIT) -> list[SearchHit]:
        """全文检索：先 AND（精度）后 OR（召回）兜底，bm25 排序。

        Args:
            query: 用户问题/关键词（中英混排、带标点都行）。
            limit: 最多返回几条（1~:data:`MAX_SEARCH_LIMIT`，越界自动夹紧）。

        Returns:
            命中列表（相关度倒序）；空查询或没有可检索词时返回空列表。

        Raises:
            LibraryError: sqlite 执行失败。
        """
        text = (query or "").strip()
        if not text:
            return []
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = DEFAULT_SEARCH_LIMIT
        count = max(1, min(count, MAX_SEARCH_LIMIT))
        rows: list[sqlite3.Row] = []
        terms: tuple[str, ...] = ()
        for require_all in (True, False):
            match_expr, terms = _build_match(text, require_all=require_all)
            if not match_expr:
                return []
            try:
                rows = self._conn.execute(_SQL_SEARCH, (match_expr, count)).fetchall()
            except sqlite3.Error as err:
                raise LibraryError(f"检索失败：{text}（{err}）") from err
            if rows:
                break
        if not rows:
            # 第三级兜底：单字/单词 OR（中文长问句整句短语几乎不可能命中），
            # 再按「命中的不同检索字个数」过滤，避免只中一个字就返回无关块。
            char_expr = _build_terms_match(terms)
            if char_expr:
                try:
                    candidates = self._conn.execute(_SQL_SEARCH, (char_expr, count * 8)).fetchall()
                except sqlite3.Error as err:
                    raise LibraryError(f"检索失败：{text}（{err}）") from err
                bigrams = _query_bigrams(text)
                rows = [
                    row
                    for row in candidates
                    if _passes_bigram_gate(str(row["text"]), bigrams, terms)
                ][:count]
        return [
            SearchHit(
                chunk=Chunk(
                    id=str(row["id"]),
                    doc_id=str(row["doc_id"]),
                    seq=int(row["seq"]),
                    text=str(row["text"]),
                ),
                score=float(row["score"] or 0.0),
                snippet=make_snippet(str(row["text"]), terms),
            )
            for row in rows
        ]

    def upsert_embeddings(self, doc_id: str, vectors: Sequence[Sequence[float]]) -> int:
        """把某份资料的块向量写进库（与切块按 ``seq`` 对齐），覆盖旧向量。

        入库本身**不调用** embedding（那会把离线可用的资料库变成必须联网）：本方法是
        可选的——调用方在 AI 启用时自己决定要不要补向量；不补就一直走关键词检索。

        Args:
            doc_id: 资料 id。
            vectors: 与切块一一对应的向量（顺序 = :attr:`Chunk.seq`）。

        Returns:
            实际写入的条数。

        Raises:
            LibraryError: 资料不存在 / 没有切块 / 条数不匹配 / 向量里有非有限值。
        """
        rows = self._conn.execute(
            "SELECT id FROM chunks WHERE doc_id = ? ORDER BY seq", (str(doc_id),)
        ).fetchall()
        if not rows:
            raise LibraryError(f"资料不存在或没有切块，无法写入向量：{doc_id}")
        if len(rows) != len(vectors):
            raise LibraryError(
                f"向量条数与切块数不匹配：{doc_id} 有 {len(rows)} 块，给了 {len(vectors)} 条"
            )
        payloads: list[tuple[str, str, int, bytes]] = []
        for row, vector in zip(rows, vectors, strict=True):
            values = [float(value) for value in vector]
            if not values:
                raise LibraryError(f"向量不能为空：{doc_id}/{row['id']}")
            if not all(math.isfinite(value) for value in values):
                raise LibraryError(f"向量里有 NaN/Inf：{doc_id}/{row['id']}")
            payloads.append((str(row["id"]), str(doc_id), len(values), _pack_vector(values)))
        try:
            with self._conn:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO chunk_vectors (chunk_id, doc_id, dim, vector)"
                    " VALUES (?, ?, ?, ?)",
                    payloads,
                )
        except sqlite3.Error as err:
            raise LibraryError(f"向量写入失败：{doc_id}（{err}）") from err
        return len(payloads)

    def vector_count(self, doc_id: str | None = None) -> int:
        """数已入库的向量条数（0 表示这份资料还没补向量）。

        Args:
            doc_id: 限定某份资料；``None`` 表示全库。

        Returns:
            向量条数。
        """
        if doc_id is None:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM chunk_vectors").fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM chunk_vectors WHERE doc_id = ?", (str(doc_id),)
            ).fetchone()
        return int(row["n"]) if row is not None else 0

    def search_vector(
        self,
        vector: Sequence[float],
        limit: int = DEFAULT_SEARCH_LIMIT,
        *,
        query: str = "",
    ) -> list[SearchHit]:
        """向量检索：按余弦相似度倒序返回（库里没有向量时返回空列表）。

        ``query`` 只用于生成 snippet 高亮（可选）：向量检索本身不知道原文关键词。

        Args:
            vector: 查询向量（与入库向量同维度）。
            limit: 最多返回几条（1~:data:`MAX_SEARCH_LIMIT`）。
            query: 原始问题（只影响 snippet，不影响排序）。

        Returns:
            命中列表（相似度倒序）；没有向量或维度不一致时返回空列表。

        Raises:
            LibraryError: sqlite 执行失败。
        """
        values = [float(value) for value in vector]
        if not values:
            return []
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = DEFAULT_SEARCH_LIMIT
        count = max(1, min(count, MAX_SEARCH_LIMIT))
        try:
            rows = self._conn.execute(
                "SELECT chunks.id AS id, chunks.doc_id AS doc_id, chunks.seq AS seq,"
                "       chunks.text AS text, chunk_vectors.dim AS dim,"
                "       chunk_vectors.vector AS vector"
                " FROM chunk_vectors JOIN chunks ON chunks.id = chunk_vectors.chunk_id",
            ).fetchall()
        except sqlite3.Error as err:
            raise LibraryError(f"向量检索失败：{err}") from err
        terms = tuple(term for _kind, term in _split_runs(query)) if query else ()
        scored: list[tuple[float, sqlite3.Row]] = []
        for row in rows:
            stored = _unpack_vector(bytes(row["vector"]), int(row["dim"]))
            if not stored:
                continue
            score = cosine_similarity(values, stored)
            if score <= 0.0:
                continue
            scored.append((score, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            SearchHit(
                chunk=Chunk(
                    id=str(row["id"]),
                    doc_id=str(row["doc_id"]),
                    seq=int(row["seq"]),
                    text=str(row["text"]),
                ),
                score=score,
                snippet=make_snippet(str(row["text"]), terms),
            )
            for score, row in scored[:count]
        ]
    def close(self) -> None:
        """关闭自己开的连接（注入的连接不动）；重复调用安全。"""
        if self._owns_conn:
            self._close_conn()

    def __enter__(self) -> LibraryIndex:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _close_conn(self) -> None:
        """关连接并把状态清干净（关失败也不抛，退出路径不能带崩）。"""
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def _delete_rows(self, doc_id: str) -> None:
        """删一份资料的切块与索引行（文档行由调用方删，便于先查后删）。

        Args:
            doc_id: :attr:`Document.id`。
        """
        self._conn.execute("DELETE FROM chunk_vectors WHERE doc_id = ?", (doc_id,))
        self._conn.execute("DELETE FROM chunks_fts WHERE doc_id = ?", (doc_id,))
        self._conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
        self._conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))

    @staticmethod
    def _row_to_document(row: sqlite3.Row) -> Document:
        """把一行 ``documents`` 还原成 :class:`Document`（坏时间戳退回当前时刻）。

        Args:
            row: ``SELECT`` 出来的行。

        Returns:
            :class:`Document`。
        """
        raw_added = str(row["added_at"] or "")
        try:
            added_at = datetime.fromisoformat(raw_added)
        except ValueError:
            added_at = datetime.now(UTC)
        return Document(
            id=str(row["id"]),
            path=str(row["path"]),
            title=str(row["title"]),
            kind=DocKind.coerce(row["kind"]),
            char_count=int(row["char_count"] or 0),
            added_at=added_at,
            sha256=str(row["sha256"] or ""),
        )

