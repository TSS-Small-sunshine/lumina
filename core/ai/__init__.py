"""AI 内核：配置、OpenAI 兼容客户端、RAG 问答（纯 core，无 UI）。

三个模块的分工：

* :mod:`core.ai.config`：``userdata/ai.json`` 读写 + api_key 混淆（**不是加密**）；
* :mod:`core.ai.client`：``/chat/completions`` 与 ``/embeddings`` 的 httpx 封装，
  带超时 / tenacity 重试 / 错误分类（401 / 429 / 网络 / 响应格式分开报）；
* :mod:`core.ai.rag`：检索 → 组 prompt → 调用 → 解析 ``[n]`` 引用；
  **没有命中就不调 API**，AI 关闭时退回纯关键词检索（离线可用）。

默认 ``enabled=False``：不配置、不联网时整个资料库照样能入库与检索。
"""

from __future__ import annotations

from core.ai.client import (
    DEFAULT_MAX_RETRIES,
    AiAuthError,
    AiClient,
    AiError,
    AiNetworkError,
    AiRateLimitError,
    AiResponseError,
)
from core.ai.config import (
    AI_CONFIG_PATH,
    DEFAULT_BASE_URL,
    DEFAULT_CHAT_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_MAX_CONTEXT_CHARS,
    DEFAULT_TIMEOUT_S,
    AiConfig,
    deobfuscate_api_key,
    load_ai_config,
    obfuscate_api_key,
    resolve_ai_config_path,
    save_ai_config,
)
from core.ai.rag import (
    DEFAULT_TOP_K,
    OFFLINE_NOTICE,
    REFUSAL_EMPTY_QUESTION,
    REFUSAL_NO_MATERIAL,
    Citation,
    RagAnswer,
    RagContext,
    answer,
    build_context,
    build_messages,
    parse_citations,
)

__all__ = [
    "AI_CONFIG_PATH",
    "DEFAULT_BASE_URL",
    "DEFAULT_CHAT_MODEL",
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_MAX_CONTEXT_CHARS",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_TIMEOUT_S",
    "DEFAULT_TOP_K",
    "OFFLINE_NOTICE",
    "REFUSAL_EMPTY_QUESTION",
    "REFUSAL_NO_MATERIAL",
    "AiAuthError",
    "AiClient",
    "AiConfig",
    "AiError",
    "AiNetworkError",
    "AiRateLimitError",
    "AiResponseError",
    "Citation",
    "RagAnswer",
    "RagContext",
    "answer",
    "build_context",
    "build_messages",
    "deobfuscate_api_key",
    "load_ai_config",
    "obfuscate_api_key",
    "parse_citations",
    "resolve_ai_config_path",
    "save_ai_config",
]

