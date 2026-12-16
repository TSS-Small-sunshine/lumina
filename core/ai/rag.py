"""RAG 问答内核：检索 → 组 prompt → 调用 → 解析 ``[n]`` 引用。

## 三条硬规则

1. **没有资料命中就不调 API**：直接返回拒答（:data:`REFUSAL_NO_MATERIAL`）。
   理由不只是省钱——让模型在空上下文上「自由发挥」正是幻觉的唯一来源，而资料问答的
   全部价值就是「有出处」；
2. **AI 关闭时关键词检索照样可用**：``config.enabled=False`` 时走离线分支，把检索到的
   原文片段连同引用一起返回，不碰网络（:class:`RagAnswer.offline`）。所以没配密钥的
   用户也能用「资料里有没有讲这个」；
3. **回答必须带引用**：prompt 里要求结论后标 ``[n]``；模型漏标时退回「本次检索到的全部
   段落」，宁可多给引用，也不让界面出现「有结论、零出处」。

## 引用编号口径

``[n]`` 里的 n 是**本次 prompt 里资料的序号（1 起）**，与 :class:`Citation.ref` 一一对应；
超出范围或重复的编号会被忽略。

## 检索路径：关键词优先，向量可选

默认走 :meth:`core.library.LibraryIndex.search`（FTS5 关键词），**不依赖 embedding**，
所以没配向量模型时整套流程完整可用。只有当「AI 已启用 + 库里已经有向量」时才先做一次
向量召回（:meth:`core.library.LibraryIndex.search_vector`）；向量服务报错或零命中会静默
退回关键词——问答不能因为缺一个可选能力就罢工。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from core.ai.client import AiClient, AiError
from core.ai.config import DEFAULT_MAX_CONTEXT_CHARS, AiConfig
from core.library.index import DEFAULT_SEARCH_LIMIT
from core.library.models import SearchHit

__all__ = [
    "DEFAULT_TOP_K",
    "OFFLINE_NOTICE",
    "REFUSAL_EMPTY_QUESTION",
    "REFUSAL_NO_MATERIAL",
    "SYSTEM_PROMPT",
    "Citation",
    "RagAnswer",
    "RagContext",
    "answer",
    "build_context",
    "build_messages",
    "parse_citations",
]

LOGGER = logging.getLogger(__name__)

#: 默认召回条数（与检索层默认一致：5 段≈2500 字，够答且有出处）。
DEFAULT_TOP_K: Final = DEFAULT_SEARCH_LIMIT
#: 空问题时的回复（不调 API，也不检索）。
REFUSAL_EMPTY_QUESTION: Final = "请先输入问题：我只回答与资料库内容相关的问题。"
#: 没有资料命中时的拒答（这是唯一「不调 API」的业务拒答）。
REFUSAL_NO_MATERIAL: Final = (
    "资料库里没有检索到与这个问题相关的内容。可以先上传对应资料，或换几个关键词再问。"
)
#: 离线分支的抬头（AI 未启用时用）。
OFFLINE_NOTICE: Final = (
    "AI 未启用：下面是资料库里与问题最相关的原文片段（打开 AI 后可生成带引用的回答）。"
)

#: system prompt：把「只用资料 / 必须标引用 / 不足就说不足」写成硬规则。
SYSTEM_PROMPT: Final = (
    "你是课程资料助理。只依据用户提供的资料回答，遵守以下规则：\n"
    "1. 只用资料里的内容，不要补充资料之外的知识，也不要编造；\n"
    "2. 每个结论后用 [n] 标注它来自第几段资料，可以标注多个；\n"
    "3. 资料不足以回答时，直接说明「资料里没有相关内容」，并说清还缺什么；\n"
    "4. 用简体中文回答：先给结论，再给必要依据，不要整段复述资料。"
)

#: 引用标记：``[1]`` / ``[12]``（只认 1~2 位，避免把 ``[2026]`` 这类年份当引用）。
_REF_PATTERN: Final = re.compile(r"\[(\d{1,2})\]")


@dataclass(frozen=True, slots=True)
class Citation:
    """一条引用：回答里的 ``[ref]`` ↔ 资料块。

    Attributes:
        ref: 引用编号（1 起，与 prompt 里的 ``[n]`` 一致）。
        chunk_id: 被引用的块 id（:attr:`core.library.Chunk.id`）。
        doc_id: 所属资料 id。
        title: 资料标题（UI 展示出处用；查不到时为空串）。
        seq: 块在文档内的序号（0 起，UI 可显示「第 3 段」）。
        snippet: 该块的原文片段（带省略号）。
    """

    ref: int
    chunk_id: str
    doc_id: str
    title: str = ""
    seq: int = 0
    snippet: str = ""


@dataclass(frozen=True, slots=True)
class RagContext:
    """一次检索拼出来的上下文（prompt 素材 + 引用表）。

    Attributes:
        text: 拼好的资料正文（每段带 ``[n]`` 与标题）。
        hits: 命中的检索结果（按相关度倒序）。
        citations: 与 ``text`` 里编号一一对应的引用。
        truncated: 是否因为 ``max_context_chars`` 截掉了后面的命中。
    """

    text: str
    hits: tuple[SearchHit, ...] = ()
    citations: tuple[Citation, ...] = ()
    truncated: bool = False

    @property
    def char_count(self) -> int:
        """上下文实际字符数（= 本次消耗的资料预算）。"""
        return len(self.text)


@dataclass(frozen=True, slots=True)
class RagAnswer:
    """一次资料问答的结果（UI 直接渲染这个对象）。

    Attributes:
        text: 回答正文（可能是拒答文案）。
        citations: 引用列表（编号升序；拒答时为空）。
        used_context_chars: 本次喂进去的资料字符数（0 = 没检索/没命中）。
        model: 实际使用的对话模型名；离线或拒答时为空串。
        refused: 是否拒答（空问题 / 没有资料命中）。
        offline: 是否离线分支（AI 未启用，只回检索片段）。
    """

    text: str
    citations: tuple[Citation, ...] = ()
    used_context_chars: int = 0
    model: str = ""
    refused: bool = False
    offline: bool = False


def _document_title(index: Any, doc_id: str, cache: dict[str, str]) -> str:
    """查资料标题（带缓存；索引对象没有 ``get_document`` 时返回空串）。

    Args:
        index: :class:`core.library.LibraryIndex` 或鸭子类型的替身。
        doc_id: 资料 id。
        cache: ``doc_id -> 标题`` 的缓存（一次问答里同一份资料只查一次）。

    Returns:
        标题；查不到为空串（不抛错——标题只是展示用）。
    """
    if doc_id in cache:
        return cache[doc_id]
    title = ""
    getter = getattr(index, "get_document", None)
    if callable(getter):
        try:
            document = getter(doc_id)
        except Exception:  # noqa: BLE001 - 标题查不到不该毁掉整个问答
            document = None
        if document is not None:
            title = str(getattr(document, "title", "") or "")
    cache[doc_id] = title
    return title


def _has_vectors(index: Any) -> bool:
    """库里是否已经有向量（没有就别为一次问答白花一次 embedding 调用）。

    Args:
        index: 资料库（鸭子类型：有 ``vector_count()`` 才算支持向量）。

    Returns:
        ``True`` 表示可以走向量召回。
    """
    counter = getattr(index, "vector_count", None)
    if not callable(counter):
        return False
    try:
        return int(counter()) > 0
    except Exception:  # noqa: BLE001 - 数不出来就当没有向量（退回关键词）
        return False


async def _vector_hits(
    query: str,
    index: Any,
    client: AiClient,
    config: AiConfig,
    top_k: int,
) -> tuple[SearchHit, ...] | None:
    """把问题向量化再召回；任何一步失败都返回 ``None``（由调用方退回关键词）。

    Args:
        query: 用户问题。
        index: 资料库。
        client: 已建好的 AI 客户端（同一份连接复用给后面的 chat）。
        config: AI 配置（取 embedding 模型名）。
        top_k: 召回条数。

    Returns:
        命中的块元组；失败或零命中返回 ``None``。
    """
    searcher = getattr(index, "search_vector", None)
    if not callable(searcher):
        return None
    try:
        vectors = await client.embed([query], model=config.embedding_model)
    except AiError as err:
        LOGGER.warning("问题向量化失败，退回关键词检索：%s", err)
        return None
    if not vectors:
        return None
    hits = tuple(searcher(vectors[0], top_k, query=query))
    return hits or None


def build_context(
    query: str,
    index: Any,
    top_k: int = DEFAULT_TOP_K,
    *,
    max_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    hits: Sequence[SearchHit] | None = None,
) -> RagContext:
    """检索并拼出喂给模型的资料上下文（``[n]`` 编号 + 标题 + 片段）。

    Args:
        query: 用户问题（也用作检索词）。
        index: 资料库（需要 ``search(query, limit)``；传 :class:`core.library.LibraryIndex`）。
        top_k: 最多取几段（``hits`` 给了就按它来）。
        max_chars: 上下文总长上限，超出就丢弃靠后的命中并置 ``truncated``。
        hits: 预先算好的命中（向量召回用）；``None`` 表示现场按关键词检索。

    Returns:
        :class:`RagContext`；没有命中时 ``text`` 为空串、``citations`` 为空元组。
    """
    question = (query or "").strip()
    if not question:
        return RagContext(text="")
    matched = tuple(hits) if hits is not None else tuple(index.search(question, top_k))
    if not matched:
        return RagContext(text="")
    titles: dict[str, str] = {}
    blocks: list[str] = []
    citations: list[Citation] = []
    used = 0
    truncated = False
    for hit in matched:
        ref = len(citations) + 1
        title = _document_title(index, hit.chunk.doc_id, titles)
        label = f"[{ref}]"
        if title:
            label += f"《{title}》"
        label += f" 第 {hit.chunk.seq + 1} 段"
        body = hit.snippet or hit.chunk.text
        block = f"{label}\n{body}"
        if used + len(block) > max_chars:
            truncated = True
            if not blocks:
                # 第一段就超长：截断也要给一段，否则等于没资料可用。
                block = block[: max(max_chars, 1)]
                blocks.append(block)
                citations.append(
                    Citation(
                        ref=ref,
                        chunk_id=hit.chunk.id,
                        doc_id=hit.chunk.doc_id,
                        title=title,
                        seq=hit.chunk.seq,
                        snippet=body,
                    )
                )
            break
        blocks.append(block)
        citations.append(
            Citation(
                ref=ref,
                chunk_id=hit.chunk.id,
                doc_id=hit.chunk.doc_id,
                title=title,
                seq=hit.chunk.seq,
                snippet=body,
            )
        )
        used += len(block)
    text = "\n\n".join(blocks)
    return RagContext(
        text=text, hits=matched, citations=tuple(citations), truncated=truncated
    )


def build_messages(question: str, context: RagContext) -> list[dict[str, str]]:
    """组 OpenAI 风格的 messages（system 规则 + user 资料与问题）。

    Args:
        question: 用户问题。
        context: :func:`build_context` 的结果。

    Returns:
        ``[{"role": "system", ...}, {"role": "user", ...}]``。
    """
    user = f"资料：\n{context.text}\n\n问题：{question.strip()}"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def parse_citations(text: str, citations: Sequence[Citation]) -> tuple[Citation, ...]:
    """从回答正文里解析 ``[n]``，映射回本次检索到的引用。

    Args:
        text: 模型回答（或离线文案）。
        citations: :class:`RagContext.citations`（编号 1 起）。

    Returns:
        命中的引用（按首次出现顺序去重）；越界编号直接丢弃。
    """
    by_ref = {citation.ref: citation for citation in citations}
    seen: list[Citation] = []
    for match in _REF_PATTERN.finditer(text or ""):
        ref = int(match.group(1))
        citation = by_ref.get(ref)
        if citation is None:
            continue
        if all(existing.ref != citation.ref for existing in seen):
            seen.append(citation)
    return tuple(seen)


async def answer(
    question: str,
    index: Any,
    config: AiConfig,
    *,
    client: AiClient | None = None,
    top_k: int = DEFAULT_TOP_K,
) -> RagAnswer:
    """回答一个关于资料的问题（检索 → 组 prompt → 调模型 → 解析引用）。

    Args:
        question: 用户问题。
        index: 资料库（:class:`core.library.LibraryIndex`）。
        config: AI 配置（``enabled=False`` 走离线分支）。
        client: 现成的 :class:`core.ai.client.AiClient`（测试注入；给了就由调用方负责关闭）。
        top_k: 召回条数。

    Returns:
        :class:`RagAnswer`。**没有资料命中时绝不调用 API**，直接返回拒答。

    Note:
        ``config.enabled`` 且库里已有向量时先走向量召回（多一次 embedding 调用），
        向量服务出错或零命中会自动退回关键词检索；其余情况全程只走 FTS5。

    Raises:
        core.ai.client.AiError: 在线分支的调用失败（密钥/限流/网络/响应格式），
            由调用方决定怎么提示；离线分支不会抛。
    """
    query = (question or "").strip()
    if not query:
        return RagAnswer(text=REFUSAL_EMPTY_QUESTION, refused=True)
    owns_client = client is None
    ai_client: AiClient | None = client
    hits: tuple[SearchHit, ...] | None = None
    try:
        # 向量召回只在「AI 已启用 + 库里确实有向量」时才试：多付一次 embedding 调用，
        # 换来的是同义改写也能命中；失败/零命中静默退回关键词（下面 build_context 负责）。
        if config.enabled and config.embedding_model and _has_vectors(index):
            ai_client = ai_client if ai_client is not None else AiClient(config)
            hits = await _vector_hits(query, index, ai_client, config, top_k)
        context = build_context(
            query,
            index,
            top_k,
            max_chars=config.max_context_chars,
            hits=hits,
        )
        if not context.text.strip() or not context.citations:
            return RagAnswer(text=REFUSAL_NO_MATERIAL, refused=True)
        if not config.enabled:
            # 离线降级：不联网，把关键词检索到的原文片段 + 引用原样返回。
            return RagAnswer(
                text=f"{OFFLINE_NOTICE}\n\n{context.text}",
                citations=context.citations,
                used_context_chars=context.char_count,
                model="",
                offline=True,
            )
        ai_client = ai_client if ai_client is not None else AiClient(config)
        text = await ai_client.chat(build_messages(query, context), model=config.chat_model)
    finally:
        if owns_client and ai_client is not None:
            await ai_client.aclose()
    citations = parse_citations(text, context.citations) or context.citations
    return RagAnswer(
        text=text,
        citations=citations,
        used_context_chars=context.char_count,
        model=config.chat_model,
    )

