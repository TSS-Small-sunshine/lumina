"""RAG 问答单测：上下文拼装、引用解析、拒答路径、离线降级、在线分支（MockTransport）。

重点验三条产品规则：**没资料不调 API**、**AI 关闭仍能关键词检索**、**回答必须带引用**。
"""

from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

from core.ai.client import AiClient
from core.ai.config import AiConfig
from core.ai.rag import (
    OFFLINE_NOTICE,
    REFUSAL_EMPTY_QUESTION,
    REFUSAL_NO_MATERIAL,
    SYSTEM_PROMPT,
    answer,
    build_context,
    build_messages,
    parse_citations,
)
from core.library import LibraryIndex

BASE_URL = "https://api.example.com/v1"
API_KEY = "sk-test-1234567890abcd"


@pytest.fixture()
def index() -> LibraryIndex:
    """两段资料的库：两份文档各一块，方便验证「多引用」。"""
    connection = sqlite3.connect(":memory:")
    library = LibraryIndex(conn=connection)
    library.add_document("鲁菜.md", text="鲁菜讲究咸鲜，代表菜有葱烧海参。", kind="md")
    library.add_document("川菜.md", text="川菜讲究麻辣，代表菜有麻婆豆腐。", kind="md")
    library.add_document("粤菜.md", text="粤菜注重原味，清蒸与煲汤见长。", kind="md")
    try:
        yield library
    finally:
        library.close()
        connection.close()


@pytest.fixture()
def empty_index() -> LibraryIndex:
    """空库：验证「没资料直接拒答」。"""
    connection = sqlite3.connect(":memory:")
    library = LibraryIndex(conn=connection)
    try:
        yield library
    finally:
        library.close()
        connection.close()


def online_config() -> AiConfig:
    """开启 AI 的配置（默认模型名与超时都走默认，便于断言）。"""
    return AiConfig(enabled=True, base_url=BASE_URL, api_key=API_KEY, timeout_s=5)


class FakeClient:
    """假的 AiClient：只记「有没有被调用」，用来证明某些路径不联网。"""

    def __init__(self) -> None:
        self.calls = 0
        self.messages: list[dict[str, str]] | None = None

    async def chat(
        self, messages: list[dict[str, str]], *, model: str | None = None, temperature: float = 0.0
    ) -> str:
        self.calls += 1
        self.messages = messages
        return "假的回答[1]"

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------- 上下文拼装


def test_build_context_numbers_hits_and_keeps_titles(index: LibraryIndex) -> None:
    """每段资料带 ``[n]``、标题、段号；引用与编号一一对应。"""
    context = build_context("菜", index, 3)
    assert context.text.startswith("[1]")
    assert "[2]" in context.text
    assert "《" in context.text
    # 三份资料都含「菜」→ 三个引用，编号从 1 开始连续
    assert [citation.ref for citation in context.citations] == [1, 2, 3]
    assert context.char_count == len(context.text) > 0
    assert context.truncated is False


def test_build_context_respects_max_chars(index: LibraryIndex) -> None:
    """超出上限就截断并打标（不能把整个库塞进 prompt）。"""
    context = build_context("菜", index, 3, max_chars=40)
    assert context.truncated is True
    assert len(context.text) <= 40
    assert context.citations


def test_build_context_empty_when_no_hit(index: LibraryIndex) -> None:
    """没命中就是空上下文（调用方据此拒答）。"""
    context = build_context("量子力学", index, 3)
    assert context.text == ""
    assert context.citations == ()
    assert build_context("", index, 3).text == ""


def test_build_messages_contains_rules_and_question(index: LibraryIndex) -> None:
    """messages：system 是硬规则，user 带资料与问题。"""
    context = build_context("鲁菜", index, 1)
    messages = build_messages("鲁菜有什么特点？", context)
    assert messages[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert "只用资料" in messages[0]["content"]
    assert "[n]" in messages[0]["content"]
    assert "鲁菜有什么特点？" in messages[1]["content"]
    assert "[1]" in messages[1]["content"]


# ---------------------------------------------------------------- 引用解析


def test_parse_citations_dedupes_and_drops_out_of_range(index: LibraryIndex) -> None:
    """``[2][2][9][2026]`` → 只留 2；越界与三位数编号一律忽略。"""
    context = build_context("菜", index, 3)
    citations = parse_citations("结论[2]，补充[2]，越界[9]，年份[2026]。", context.citations)
    assert [citation.ref for citation in citations] == [2]
    assert citations[0].chunk_id == context.citations[1].chunk_id
    assert parse_citations("没有任何标注", context.citations) == ()


# ---------------------------------------------------------------- 拒答 / 离线


async def test_empty_question_is_refused(empty_index: LibraryIndex) -> None:
    """空问题不检索、不调 API。"""
    client = FakeClient()
    result = await answer("   ", empty_index, online_config(), client=client)  # type: ignore[arg-type]
    assert result.refused is True
    assert result.text == REFUSAL_EMPTY_QUESTION
    assert result.citations == ()
    assert client.calls == 0


async def test_no_material_refuses_without_calling_api(empty_index: LibraryIndex) -> None:
    """**没资料命中就直接拒答，一次网络都不发**（这是幻觉的唯一来源）。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "[1]"}}]})

    client = AiClient(online_config(), transport=httpx.MockTransport(handler), retry_wait_s=0)
    try:
        result = await answer("量子力学是什么", empty_index, online_config(), client=client)
    finally:
        await client.aclose()
    assert result.refused is True
    assert result.text == REFUSAL_NO_MATERIAL
    assert result.citations == ()
    assert result.used_context_chars == 0
    assert calls == 0


async def test_disabled_ai_falls_back_to_keyword_hits(index: LibraryIndex) -> None:
    """AI 关闭 = 离线降级：返回检索片段 + 引用，仍然不联网。"""
    client = FakeClient()
    result = await answer("鲁菜", index, AiConfig(), client=client)  # type: ignore[arg-type]
    assert client.calls == 0
    assert result.offline is True
    assert result.refused is False
    assert result.model == ""
    assert result.text.startswith(OFFLINE_NOTICE)
    assert "鲁菜" in result.text
    assert result.citations
    assert result.used_context_chars > 0


# ---------------------------------------------------------------- 在线分支


async def test_answer_online_parses_citations(index: LibraryIndex) -> None:
    """在线：模型回答里的 ``[2]`` 映射回第二段资料，模型名如实回填。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "结论[2]。"}}]})

    config = online_config()
    client = AiClient(config, transport=httpx.MockTransport(handler), retry_wait_s=0)
    try:
        result = await answer("菜", index, config, client=client)
    finally:
        await client.aclose()
    assert result.refused is False
    assert result.offline is False
    assert result.model == config.chat_model
    assert [citation.ref for citation in result.citations] == [2]
    assert result.used_context_chars > 0
    assert len(seen) == 1
    payload = json.loads(seen[0].content)
    assert payload["model"] == config.chat_model
    assert "资料：" in payload["messages"][1]["content"]


async def test_answer_falls_back_to_all_citations_when_model_omits_refs(index: LibraryIndex) -> None:
    """模型忘标引用时退回本次检索到的全部段落（界面不能出现「零出处」）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "资料里没有相关内容。"}}]})

    config = online_config()
    context = build_context("菜", index, 3)
    client = AiClient(config, transport=httpx.MockTransport(handler), retry_wait_s=0)
    try:
        result = await answer("菜", index, config, client=client, top_k=3)
    finally:
        await client.aclose()
    assert result.citations
    assert len(result.citations) == len(context.citations)


async def test_answer_uses_vector_recall_when_available(index: LibraryIndex) -> None:
    """库里已有向量 + AI 启用 → 走向量召回：关键词搜不中的问法也能定位到资料。"""
    documents = {document.title: document for document in index.list_documents()}
    index.upsert_embeddings(documents["鲁菜"].id, [[1.0, 0.0]])
    index.upsert_embeddings(documents["川菜"].id, [[0.0, 1.0]])
    index.upsert_embeddings(documents["粤菜"].id, [[0.0, 1.0]])
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "偏咸鲜[1]"}}]})

    config = online_config()
    client = AiClient(config, transport=httpx.MockTransport(handler), retry_wait_s=0)
    try:
        result = await answer("推荐一道硬菜", index, config, client=client)
    finally:
        await client.aclose()
    assert result.refused is False
    assert [citation.ref for citation in result.citations] == [1]
    # 先向量化（一次 embeddings），再对话（一次 chat）
    assert [
        "embeddings" if request.url.path.endswith("/embeddings") else "chat" for request in seen
    ] == ["embeddings", "chat"]
    prompt = json.loads(seen[1].content)["messages"][1]["content"]
    assert "鲁菜讲究咸鲜" in prompt
    # 关键词检索会命中三份（都含「菜」），向量只召回鲁菜 → 证明走的是向量这条路
    assert "川菜讲究麻辣" not in prompt


async def test_answer_falls_back_to_keyword_when_embedding_fails(index: LibraryIndex) -> None:
    """向量服务报错不能毁掉问答：自动退回关键词检索，照常出带引用的回答。"""
    document = index.list_documents()[0]
    index.upsert_embeddings(document.id, [[1.0, 0.0]])
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(401, json={"error": "no embedding permission"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "鲁菜咸鲜[1]"}}]})

    config = online_config()
    client = AiClient(config, transport=httpx.MockTransport(handler), retry_wait_s=0)
    try:
        result = await answer("鲁菜", index, config, client=client)
    finally:
        await client.aclose()
    assert result.refused is False
    assert result.offline is False
    assert result.citations
    # 向量化失败一次后仍然继续对话（用关键词结果）
    assert [
        "embeddings" if request.url.path.endswith("/embeddings") else "chat" for request in seen
    ] == ["embeddings", "chat"]

