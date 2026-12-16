"""OpenAI 兼容接口客户端：``/chat/completions`` + ``/embeddings``（httpx + tenacity）。

为什么自己写而不引 openai SDK：项目依赖表里没有官方 SDK（本任务也不许加），而这层
只需要两个 POST，自己写反而能把**超时 / 重试 / 错误分类**这三件最影响体验的事定死。

* 超时：``AiConfig.timeout_s`` 一次性传给整个请求（连接/读取/写入/池都用它），
  不做「只限连接」这种假超时；
* 重试：tenacity，**最多重试 :data:`DEFAULT_MAX_RETRIES` 次**（合计 3 次尝试），只重试
  「可能下一次就好」的错误——网络错误（含超时、5xx）与 429 限流；401/403 与响应格式
  错误**不重试**（重试只会把错误密码再发两遍）；
* 错误分类：:class:`AiAuthError` / :class:`AiRateLimitError` / :class:`AiNetworkError` /
  :class:`AiResponseError` 四个子类，UI 能分别提示「改密钥」「等一会儿」「查网络」
  「换模型」；
* 测试：``httpx.MockTransport`` 注入，**不联网**（见 ``tests/test_ai_client.py``）。

密钥只在内存里拼 ``Authorization`` 头，**任何异常消息都不带它**（会被打进日志/截图）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_fixed,
)

from core.ai.config import AiConfig

__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_WAIT_S",
    "AiAuthError",
    "AiClient",
    "AiError",
    "AiNetworkError",
    "AiRateLimitError",
    "AiResponseError",
]

LOGGER = logging.getLogger(__name__)

#: 最多重试次数（不含首次请求）：2 → 合计最多 3 次尝试。
DEFAULT_MAX_RETRIES: Final = 2
#: 重试间隔（秒，固定间隔）。测试传 0 让用例保持秒级。
DEFAULT_RETRY_WAIT_S: Final = 0.2

#: 请求头里的 UA（服务端日志里能认出是哪个客户端，别用默认 python-httpx）。
USER_AGENT: Final = "lumina/0.1"
#: 需要重试的 HTTP 状态：408/425 是「稍后重试」，5xx 是服务端抖动，429 是限流。
RETRY_STATUS: Final = frozenset({408, 425, 429, 500, 502, 503, 504})


class AiError(RuntimeError):
    """AI 调用失败的基类（消息可直接展示给用户）。"""


class AiAuthError(AiError):
    """401 / 403：密钥无效、过期或没有该模型权限（**不重试**）。"""


class AiRateLimitError(AiError):
    """429：限流 / 额度用完（会重试有限次，仍失败就报这个）。"""


class AiNetworkError(AiError):
    """连不上 / 超时 / 5xx（会重试有限次）。"""


class AiResponseError(AiError):
    """响应能拿到但不是预期结构（JSON 坏了、缺字段、条数对不上）。"""


class AiClient:
    """一个 OpenAI 兼容接口的异步客户端。

    典型用法::

        config = load_ai_config()
        async with AiClient(config) as client:
            answer = await client.chat([{"role": "user", "content": "你好"}])

    ``transport`` / ``http_client`` 只给测试与特殊部署用：传了 ``http_client`` 就不再
    自己建连接池（:meth:`aclose` 也不会关它——谁开谁关）。
    """

    __slots__ = ("_client", "_http_client", "_owns_client", "_retrying", "_transport", "config")

    def __init__(
        self,
        config: AiConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_wait_s: float = DEFAULT_RETRY_WAIT_S,
    ) -> None:
        """保存配置与传输层参数；真正的连接在第一次请求时建立（懒加载）。

        Args:
            config: AI 配置（地址 / 密钥 / 模型 / 超时）。
            transport: 自定义传输层（测试用 ``httpx.MockTransport``）。
            http_client: 现成的 ``AsyncClient``（给了就复用它，不再建）。
            max_retries: 最多重试次数，0 表示不重试。
            retry_wait_s: 重试间隔秒数（测试传 0）。
        """
        self.config = config
        self._transport = transport
        self._http_client = http_client
        self._owns_client = http_client is None
        self._client: httpx.AsyncClient | None = http_client
        attempts = max(int(max_retries), 0) + 1
        self._retrying = AsyncRetrying(
            stop=stop_after_attempt(attempts),
            wait=wait_fixed(max(float(retry_wait_s), 0.0)),
            retry=retry_if_exception_type((AiNetworkError, AiRateLimitError)),
            reraise=True,
        )

    @property
    def host(self) -> str:
        """接口主机名（错误消息用；不带路径，也不带密钥）。"""
        return urlsplit(self.config.base_url).netloc or self.config.base_url

    async def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
    ) -> str:
        """调 ``/chat/completions``，返回第一条候选的文本。

        Args:
            messages: OpenAI 风格的 ``[{"role": ..., "content": ...}]``。
            model: 模型名；缺省用 :attr:`AiConfig.chat_model`。
            temperature: 采样温度（问答默认 0，尽量稳定、少发散）。

        Returns:
            模型回复的纯文本（已去首尾空白）。

        Raises:
            AiAuthError: 密钥问题。
            AiRateLimitError: 限流且重试仍失败。
            AiNetworkError: 网络/超时/5xx 且重试仍失败。
            AiResponseError: 响应结构不对或回复为空。
        """
        if not messages:
            raise AiResponseError("messages 不能为空：至少给一条 user 消息")
        payload: dict[str, Any] = {
            "model": model or self.config.chat_model,
            "messages": [{"role": str(item.get("role", "user")), "content": str(item.get("content", ""))} for item in messages],
            "temperature": float(temperature),
        }
        data = await self._post("chat/completions", payload)
        content = _extract_chat_content(data)
        if not content.strip():
            raise AiResponseError("接口返回了空回复：换个模型或稍后再试")
        return content.strip()

    async def embed(self, texts: Sequence[str], *, model: str | None = None) -> list[list[float]]:
        """调 ``/embeddings``，返回与输入等长的向量列表（顺序与输入一致）。

        Args:
            texts: 待向量化的文本（空列表直接返回空列表，不发请求）。
            model: 模型名；缺省用 :attr:`AiConfig.embedding_model`。

        Returns:
            每条文本一个浮点向量。

        Raises:
            AiAuthError: 密钥问题。
            AiRateLimitError: 限流且重试仍失败。
            AiNetworkError: 网络/超时/5xx 且重试仍失败。
            AiResponseError: 条数对不上或向量不是数字。
        """
        items = [str(item) for item in texts]
        if not items:
            return []
        payload: dict[str, Any] = {
            "model": model or self.config.embedding_model,
            "input": items,
        }
        data = await self._post("embeddings", payload)
        return _extract_embeddings(data, len(items))

    async def aclose(self) -> None:
        """关闭自己建的连接池（外部传进来的不动）；重复调用安全。

        Returns:
            ``None``。
        """
        client, self._client = self._client, None
        if client is None or not self._owns_client:
            return
        try:
            await client.aclose()
        except Exception as err:  # noqa: BLE001 - 关闭失败不该影响退出流程
            LOGGER.warning("关闭 AI 连接池失败（忽略）：%s", err)

    async def __aenter__(self) -> AiClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST 一次（带重试），返回解析好的 JSON 对象。

        Args:
            path: 相对路径（``chat/completions`` / ``embeddings``）。
            payload: 请求体。

        Returns:
            JSON 对象。

        Raises:
            AiAuthError: 401 / 403。
            AiRateLimitError: 429。
            AiNetworkError: 超时 / 连接失败 / 5xx。
            AiResponseError: 其它 4xx 或响应不是 JSON 对象。
        """
        return await self._retrying(self._post_once, path, payload)

    async def _post_once(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """真正发一次请求（不含重试）；HTTP 状态在这里翻译成上面四个异常。

        Args:
            path: 相对路径。
            payload: 请求体。

        Returns:
            JSON 对象。

        Raises:
            AiAuthError: 401 / 403。
            AiRateLimitError: 429。
            AiNetworkError: 超时 / 连接失败 / 5xx。
            AiResponseError: 其它 4xx 或响应不是 JSON 对象。
        """
        client = self._ensure_client()
        url = f"{self.config.base_url.rstrip('/')}/{path.lstrip('/')}"
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        try:
            response = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as err:
            raise AiNetworkError(
                f"请求 {self.host} 超时（{self.config.timeout_s:g} 秒）：检查网络，或在设置里调大超时"
            ) from err
        except httpx.HTTPError as err:
            raise AiNetworkError(f"连接 {self.host} 失败：{err}") from err
        status = response.status_code
        if status in (401, 403):
            raise AiAuthError(f"{self.host} 拒绝访问（HTTP {status}）：检查 API Key 是否有效、是否有该模型权限")
        if status == 429:
            raise AiRateLimitError(f"{self.host} 限流或额度用完（HTTP 429）：稍后再试或换密钥")
        if status in RETRY_STATUS or status >= 500:
            raise AiNetworkError(f"{self.host} 服务端异常（HTTP {status}）：稍后重试")
        if status >= 400:
            raise AiResponseError(f"{self.host} 拒绝了请求（HTTP {status}）：{_brief(response)}")
        try:
            data = response.json()
        except ValueError as err:
            raise AiResponseError(f"{self.host} 返回的不是合法 JSON（HTTP {status}）") from err
        if not isinstance(data, dict):
            raise AiResponseError(f"{self.host} 返回的 JSON 不是对象：{type(data).__name__}")
        return data

    def _ensure_client(self) -> httpx.AsyncClient:
        """懒建 ``AsyncClient``（超时取 :attr:`AiConfig.timeout_s`）。

        Returns:
            可用的异步客户端。
        """
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.config.timeout_s),
                transport=self._transport,
                headers={"User-Agent": USER_AGENT},
            )
        return self._client


def _brief(response: httpx.Response, *, limit: int = 200) -> str:
    """截断响应体，仅供错误消息使用（避免把整页 HTML 打进日志）。

    Args:
        response: httpx 响应。
        limit: 最多保留字符数。

    Returns:
        单行摘要（可能为空串）。
    """
    try:
        text = response.text
    except Exception:  # noqa: BLE001 - 读 body 失败不该盖住原始错误
        return ""
    flat = " ".join(text.split())
    return flat[:limit]


def _extract_chat_content(data: Mapping[str, Any]) -> str:
    """从 ``/chat/completions`` 响应里取正文（兼容 content 为字符串或分段数组）。

    Args:
        data: 响应 JSON。

    Returns:
        回复正文（可能是空串，由调用方判空）。

    Raises:
        AiResponseError: 缺 ``choices`` 或结构不认识。
    """
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise AiResponseError("接口响应里没有 choices：确认 base_url 指向 OpenAI 兼容服务")
    first = choices[0]
    if not isinstance(first, Mapping):
        raise AiResponseError("接口响应的 choices[0] 不是对象")
    message = first.get("message")
    if not isinstance(message, Mapping):
        raise AiResponseError("接口响应的 choices[0] 里没有 message")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(str(part["text"]))
        return "".join(parts)
    if content is None:
        return ""
    raise AiResponseError(f"接口响应的 message.content 类型不认识：{type(content).__name__}")


def _extract_embeddings(data: Mapping[str, Any], expected: int) -> list[list[float]]:
    """从 ``/embeddings`` 响应里按 ``index`` 还原成与输入同序的向量列表。

    Args:
        data: 响应 JSON。
        expected: 输入条数。

    Returns:
        向量列表（浮点）。

    Raises:
        AiResponseError: 条数对不上 / 缺 embedding / 向量里不是数字。
    """
    items = data.get("data")
    if not isinstance(items, list):
        raise AiResponseError("接口响应里没有 data 数组：确认 base_url 指向 OpenAI 兼容服务")
    if len(items) != expected:
        raise AiResponseError(f"向量条数对不上：请求 {expected} 条，返回 {len(items)} 条")
    ordered = sorted(
        items,
        key=lambda item: int(item.get("index", 0)) if isinstance(item, Mapping) else 0,
    )
    vectors: list[list[float]] = []
    for item in ordered:
        if not isinstance(item, Mapping):
            raise AiResponseError("接口响应的 data 元素不是对象")
        embedding = item.get("embedding")
        if not isinstance(embedding, list) or not embedding:
            raise AiResponseError("接口响应的 data 元素缺少 embedding 数组")
        vector: list[float] = []
        for value in embedding:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise AiResponseError(f"向量里出现非数字：{value!r}")
            vector.append(float(value))
        vectors.append(vector)
    return vectors

