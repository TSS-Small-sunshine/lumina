"""AI 客户端单测：``httpx.MockTransport`` 打桩，**不联网**。

覆盖任务要求的四类结果：成功 / 401 / 429 / 超时，外加响应结构错误、向量的顺序还原、
重试次数上限、以及「异常消息里不许出现密钥」。
"""

from __future__ import annotations

import json

import httpx
import pytest

from core.ai.client import (
    DEFAULT_MAX_RETRIES,
    AiAuthError,
    AiClient,
    AiNetworkError,
    AiRateLimitError,
    AiResponseError,
)
from core.ai.config import AiConfig

BASE_URL = "https://api.example.com/v1"
API_KEY = "sk-test-1234567890abcd"


def make_config(**overrides: object) -> AiConfig:
    """测试用配置：开启 + 有密钥 + 短超时（不真的等）。"""
    payload: dict[str, object] = {
        "enabled": True,
        "base_url": BASE_URL,
        "api_key": API_KEY,
        "timeout_s": 5,
    }
    payload.update(overrides)
    return AiConfig(**payload)  # type: ignore[arg-type]


def make_client(handler, *, max_retries: int = DEFAULT_MAX_RETRIES, **overrides: object) -> AiClient:
    """用 MockTransport 包一个客户端（重试间隔 0，用例秒级）。"""
    return AiClient(
        make_config(**overrides),
        transport=httpx.MockTransport(handler),
        max_retries=max_retries,
        retry_wait_s=0,
    )


def chat_ok(content: str) -> dict[str, object]:
    """构造一个合法的 chat 响应体。"""
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


MESSAGES = [{"role": "user", "content": "鲁菜有什么特点？"}]


async def test_chat_success_sends_openai_payload() -> None:
    """成功路径：URL / 鉴权头 / 请求体 / 返回值都对。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=chat_ok("鲁菜讲究咸鲜[1]。"))

    client = make_client(handler)
    try:
        text = await client.chat(MESSAGES, temperature=0.2)
    finally:
        await client.aclose()
    assert text == "鲁菜讲究咸鲜[1]。"
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == f"{BASE_URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    payload = json.loads(request.content)
    assert payload["model"] == make_config().chat_model
    assert payload["temperature"] == 0.2
    assert payload["messages"] == MESSAGES


async def test_chat_content_can_be_parts_list() -> None:
    """兼容 ``content`` 为分段数组的新版响应。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": [{"text": "第一段"}, {"text": "第二段"}]}}]},
        )

    client = make_client(handler)
    try:
        assert await client.chat(MESSAGES) == "第一段第二段"
    finally:
        await client.aclose()


async def test_chat_401_raises_auth_error_without_retry() -> None:
    """401 不重试（重试只会把错误密钥再发一遍），消息里不能带密钥。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    client = make_client(handler)
    try:
        with pytest.raises(AiAuthError) as excinfo:
            await client.chat(MESSAGES)
    finally:
        await client.aclose()
    assert calls == 1
    assert API_KEY not in str(excinfo.value)
    assert "401" in str(excinfo.value)


async def test_chat_429_retries_then_succeeds() -> None:
    """429 是可重试错误：第 3 次成功就该返回结果。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(429, json={"error": "rate limited"})
        return httpx.Response(200, json=chat_ok("ok"))

    client = make_client(handler, max_retries=2)
    try:
        assert await client.chat(MESSAGES) == "ok"
    finally:
        await client.aclose()
    assert calls == 3


async def test_chat_429_exhausts_retries() -> None:
    """一直 429 → 重试次数用完后抛 AiRateLimitError。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, json={"error": "rate limited"})

    client = make_client(handler, max_retries=1)
    try:
        with pytest.raises(AiRateLimitError):
            await client.chat(MESSAGES)
    finally:
        await client.aclose()
    assert calls == 2


async def test_chat_timeout_raises_network_error() -> None:
    """超时归到 AiNetworkError（可重试），最多 1 + DEFAULT_MAX_RETRIES 次。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectTimeout("连接超时", request=request)

    client = make_client(handler)
    try:
        with pytest.raises(AiNetworkError) as excinfo:
            await client.chat(MESSAGES)
    finally:
        await client.aclose()
    assert calls == 1 + DEFAULT_MAX_RETRIES
    assert "超时" in str(excinfo.value)


async def test_chat_503_is_network_error() -> None:
    """5xx 当服务端抖动处理（可重试）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service unavailable")

    client = make_client(handler, max_retries=0)
    try:
        with pytest.raises(AiNetworkError):
            await client.chat(MESSAGES)
    finally:
        await client.aclose()


async def test_chat_broken_json_is_response_error() -> None:
    """能通但响应不是 JSON → AiResponseError，且不重试。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, text="<html>不是 JSON</html>")

    client = make_client(handler)
    try:
        with pytest.raises(AiResponseError):
            await client.chat(MESSAGES)
    finally:
        await client.aclose()
    assert calls == 1


async def test_chat_missing_choices_is_response_error() -> None:
    """结构不对（比如 base_url 指到了静态站）要明确报出来。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "nope"})

    client = make_client(handler)
    try:
        with pytest.raises(AiResponseError) as excinfo:
            await client.chat(MESSAGES)
    finally:
        await client.aclose()
    assert "choices" in str(excinfo.value)


async def test_empty_messages_rejected_without_request() -> None:
    """空 messages 是调用方 bug，本地就拦掉，别浪费一次请求。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=chat_ok("不该走到这里"))

    client = make_client(handler)
    try:
        with pytest.raises(AiResponseError):
            await client.chat([])
    finally:
        await client.aclose()
    assert calls == 0


async def test_embed_restores_input_order() -> None:
    """向量条数一致、按 index 还原顺序（服务端可能乱序返回）。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.3, 0.4]},
                    {"index": 0, "embedding": [0.1, 0.2]},
                ]
            },
        )

    client = make_client(handler)
    try:
        vectors = await client.embed(["第一段", "第二段"])
    finally:
        await client.aclose()
    assert vectors == [[0.1, 0.2], [0.3, 0.4]]
    assert str(seen[0].url) == f"{BASE_URL}/embeddings"
    assert json.loads(seen[0].content)["input"] == ["第一段", "第二段"]


async def test_embed_count_mismatch_is_response_error() -> None:
    """返回条数对不上就是错的（不能错位拼进向量库）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]})

    client = make_client(handler)
    try:
        with pytest.raises(AiResponseError):
            await client.embed(["甲", "乙"])
    finally:
        await client.aclose()


async def test_embed_empty_input_makes_no_request() -> None:
    """空输入直接返回空列表（不白跑一次网络）。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"data": []})

    client = make_client(handler)
    try:
        assert await client.embed([]) == []
    finally:
        await client.aclose()
    assert calls == 0


async def test_external_http_client_is_not_closed() -> None:
    """外部传进来的连接池由调用方负责关（谁开谁关）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=chat_ok("ok"))

    outer = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AiClient(make_config(), http_client=outer, retry_wait_s=0)
    try:
        assert await client.chat(MESSAGES) == "ok"
        await client.aclose()
        assert outer.is_closed is False
    finally:
        await outer.aclose()


async def test_aclose_is_idempotent() -> None:
    """重复关闭不抛错（退出路径会被调多次）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=chat_ok("ok"))

    client = make_client(handler)
    await client.aclose()
    await client.aclose()


def test_host_property_has_no_path() -> None:
    """错误消息里只报主机名，不报路径、更不报密钥。"""
    assert AiClient(make_config()).host == "api.example.com"

