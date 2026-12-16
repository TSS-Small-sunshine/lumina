"""AI 配置：``userdata/ai.json`` 的读写 + api_key 混淆（需求：默认关闭、本地存密钥）。

## api_key 的存储口径（务必读清楚）

``api_key`` 落盘前做 **base64 + 本机用户名盐值的异或混淆**（:func:`obfuscate_api_key`）。
这**不是加密**：盐就是 ``getpass.getuser()``，本机任何人都能复现，拿到文件也能还原。
它只解决「打开配置文件一眼看穿密钥」「截图/录屏时被肩窥」这两件事。真正要保密请用
系统凭据管理器或环境变量，本项目不假装自己做到了那一步。

混淆串带 ``enc:`` 前缀：读的时候没有前缀就当成用户手填的明文（原样接受），这样手改
配置文件不会把整份配置读坏。

## 读取策略

与 :mod:`app.config` 一致：文件缺失 / JSON 坏了 / 字段非法**一律退回默认值**，绝不因为
一个手改坏的 JSON 把资料页拦在启动阶段。默认 ``enabled=False``：不配置也能用（离线检索）。
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import json
import logging
import math
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "AI_CONFIG_PATH",
    "DEFAULT_BASE_URL",
    "DEFAULT_CHAT_MODEL",
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_MAX_CONTEXT_CHARS",
    "DEFAULT_TIMEOUT_S",
    "ENCODED_PREFIX",
    "AiConfig",
    "deobfuscate_api_key",
    "load_ai_config",
    "obfuscate_api_key",
    "resolve_ai_config_path",
    "save_ai_config",
]

LOGGER = logging.getLogger(__name__)

#: 仓库根（``core/ai/config.py`` 往上两级）：``userdata/`` 相对它定位。
REPO_ROOT: Final = Path(__file__).resolve().parents[2]
#: 默认配置文件（``userdata/`` 在 .gitignore 里，属于运行期数据）。
AI_CONFIG_PATH: Final = REPO_ROOT / "userdata" / "ai.json"

#: 默认接口地址：OpenAI 兼容服务；本地/第三方把 base_url 换成自己的即可。
DEFAULT_BASE_URL: Final = "https://api.openai.com/v1"
#: 默认对话模型。
DEFAULT_CHAT_MODEL: Final = "gpt-4o-mini"
#: 默认向量模型（v1 检索走关键词，暂不调用；留给后续向量召回）。
DEFAULT_EMBEDDING_MODEL: Final = "text-embedding-3-small"
#: 默认请求超时（秒）。
DEFAULT_TIMEOUT_S: Final = 30.0
#: 默认喂给模型的资料字符上限（约 2500 字中文，够 5 段资料且不撑爆上下文）。
DEFAULT_MAX_CONTEXT_CHARS: Final = 4000

#: 超时合法区间（秒）。
MIN_TIMEOUT_S: Final = 1.0
MAX_TIMEOUT_S: Final = 600.0
#: 上下文上限合法区间（字符）。
MIN_CONTEXT_CHARS: Final = 200
MAX_CONTEXT_CHARS: Final = 20_000

#: 混淆串前缀（没有这个前缀的 api_key 视为用户手填的明文）。
ENCODED_PREFIX: Final = "enc:"


def resolve_ai_config_path(path: Path | str | None = None) -> Path:
    """配置文件路径：显式传入优先（测试注入临时文件），否则用户数据目录默认位置。

    Args:
        path: 显式路径；``None`` 用 :data:`AI_CONFIG_PATH`。

    Returns:
        配置文件的 :class:`Path`。
    """
    if path is None:
        return AI_CONFIG_PATH
    return path if isinstance(path, Path) else Path(str(path))


def _user_salt() -> bytes:
    """取本机用户名盐值（取不到就用固定串，保证可复现）。

    Returns:
        32 字节盐（用户名哈希，不含明文用户名）。
    """
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - 极端环境（无 /etc/passwd、无 USERNAME）下不应炸
        user = ""
    return hashlib.sha256(f"lumina::{user or 'anonymous'}".encode()).digest()


def _xor(data: bytes, salt: bytes) -> bytes:
    """用盐值做循环异或（对称，同一个函数既加密也解密）。

    Args:
        data: 待处理字节。
        salt: 32 字节盐。

    Returns:
        等长字节串。
    """
    return bytes(byte ^ salt[index % len(salt)] for index, byte in enumerate(data))


def obfuscate_api_key(plain: str) -> str:
    """把 api_key 混淆成可落盘的字符串（base64 + 用户名盐异或，**不是加密**）。

    Args:
        plain: 明文密钥（空串原样返回）。

    Returns:
        ``enc:`` 前缀的混淆串。
    """
    if not plain:
        return ""
    blended = _xor(plain.encode("utf-8"), _user_salt())
    return ENCODED_PREFIX + base64.urlsafe_b64encode(blended).decode("ascii")


def deobfuscate_api_key(stored: str) -> str:
    """还原 api_key；没有 ``enc:`` 前缀的当明文（手改配置兼容）。

    Args:
        stored: 配置文件里读到的值。

    Returns:
        明文密钥；解码失败返回空串（不抛错，密钥读不出来就当没配）。
    """
    text = (stored or "").strip()
    if not text:
        return ""
    if not text.startswith(ENCODED_PREFIX):
        return text
    payload = text[len(ENCODED_PREFIX) :]
    try:
        blended = base64.urlsafe_b64decode(payload.encode("ascii"))
    except (ValueError, TypeError):
        return ""
    try:
        return _xor(blended, _user_salt()).decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _normalize_enabled(value: object) -> bool:
    """开关：认 ``true/false/on/off/1/0`` 与布尔，其它一律关。

    Args:
        value: 任意 JSON 值。

    Returns:
        ``True`` 表示启用 AI。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _normalize_base_url(value: object) -> str:
    """接口地址：只接受 http(s)，去掉尾部斜杠；非法值回默认（不拦启动）。

    Args:
        value: 任意 JSON 值。

    Returns:
        规整后的 base_url。
    """
    text = str(value or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        return DEFAULT_BASE_URL
    return text.rstrip("/")


def _normalize_text_field(value: object, default: str) -> str:
    """模型名一类的小字段：去空白，空串回默认。

    Args:
        value: 任意 JSON 值。
        default: 缺省值。

    Returns:
        非空字符串。
    """
    text = str(value or "").strip()
    return text or default


def _normalize_timeout(value: object) -> float:
    """超时：非数字/非有限值回默认，越界夹到 1~600 秒。

    Args:
        value: 任意 JSON 值。

    Returns:
        合法超时秒数。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return DEFAULT_TIMEOUT_S
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    if not math.isfinite(timeout):
        return DEFAULT_TIMEOUT_S
    return min(max(timeout, MIN_TIMEOUT_S), MAX_TIMEOUT_S)


def _normalize_max_context(value: object) -> int:
    """上下文上限：非整数回默认，越界夹到 200~20000 字。

    Args:
        value: 任意 JSON 值。

    Returns:
        合法字符上限。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return DEFAULT_MAX_CONTEXT_CHARS
    try:
        chars = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONTEXT_CHARS
    return min(max(chars, MIN_CONTEXT_CHARS), MAX_CONTEXT_CHARS)


class AiConfig(BaseModel):
    """一份完整的 AI 配置（字段即 ``userdata/ai.json`` 的键）。

    构造时逐字段归一化（``mode="before"`` 校验器），所以拿到的永远是合法值，
    使用点不需要再判一次。

    Attributes:
        enabled: 是否启用在线 AI（默认 ``False``：只用离线关键词检索）。
        base_url: OpenAI 兼容接口根地址（``https://host/v1``）。
        api_key: 明文密钥（**只在内存里**；落盘走混淆，见模块 docstring）。
        chat_model: 对话模型名。
        embedding_model: 向量模型名（v1 检索不调用，留给后续）。
        timeout_s: 单次请求超时（秒，1~600）。
        max_context_chars: 一次问答最多喂多少字资料（200~20000）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    chat_model: str = DEFAULT_CHAT_MODEL
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_context_chars: int = Field(default=DEFAULT_MAX_CONTEXT_CHARS, ge=MIN_CONTEXT_CHARS)

    @field_validator("enabled", mode="before")
    @classmethod
    def _validate_enabled(cls, value: object) -> bool:
        return _normalize_enabled(value)

    @field_validator("base_url", mode="before")
    @classmethod
    def _validate_base_url(cls, value: object) -> str:
        return _normalize_base_url(value)

    @field_validator("chat_model", mode="before")
    @classmethod
    def _validate_chat_model(cls, value: object) -> str:
        return _normalize_text_field(value, DEFAULT_CHAT_MODEL)

    @field_validator("embedding_model", mode="before")
    @classmethod
    def _validate_embedding_model(cls, value: object) -> str:
        return _normalize_text_field(value, DEFAULT_EMBEDDING_MODEL)

    @field_validator("api_key", mode="before")
    @classmethod
    def _validate_api_key(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("timeout_s", mode="before")
    @classmethod
    def _validate_timeout(cls, value: object) -> float:
        return _normalize_timeout(value)

    @field_validator("max_context_chars", mode="before")
    @classmethod
    def _validate_max_context(cls, value: object) -> int:
        return _normalize_max_context(value)

    @property
    def has_api_key(self) -> bool:
        """是否填了密钥（本地 Ollama 一类服务可以不填）。"""
        return bool(self.api_key)

    @property
    def is_ready(self) -> bool:
        """是否具备在线问答条件（开关打开 + 地址合法）。"""
        return self.enabled and bool(self.base_url)

    def masked(self) -> str:
        """脱敏展示：``sk-****abcd``（长度太短则只显示 ``****``）。

        Returns:
            可安全打进日志/界面的字符串；没配密钥返回空串。
        """
        key = self.api_key.strip()
        if not key:
            return ""
        if len(key) <= 10:
            return "****"
        # 只有 OpenAI 系（sk- 开头）才露前 3 位；其它前缀一律不露，避免泄出服务商信息。
        head = key[:3] if key.startswith("sk-") else ""
        return f"{head}****{key[-4:]}"

    def to_dict(self) -> dict[str, Any]:
        """落盘用的字典（api_key 走混淆；键序固定，方便人肉查看与 diff）。

        Returns:
            可直接 ``json.dumps`` 的字典。
        """
        return {
            "_note": "api_key 为 base64+用户名盐混淆（不是加密，只防肩窥）；可手填明文，读的时候原样接受。",
            "enabled": self.enabled,
            "base_url": self.base_url,
            "api_key": obfuscate_api_key(self.api_key),
            "chat_model": self.chat_model,
            "embedding_model": self.embedding_model,
            "timeout_s": round(self.timeout_s, 1),
            "max_context_chars": self.max_context_chars,
        }

    @classmethod
    def from_dict(cls, raw: object) -> AiConfig:
        """从任意 JSON 值还原配置：只读认识的键，非法值靠归一化兜底。

        Args:
            raw: ``json.loads`` 的结果（可以是任意类型）。

        Returns:
            :class:`AiConfig` 实例。
        """
        data = raw if isinstance(raw, dict) else {}
        return cls(
            enabled=data.get("enabled", False),
            base_url=data.get("base_url", DEFAULT_BASE_URL),
            api_key=deobfuscate_api_key(str(data.get("api_key") or "")),
            chat_model=data.get("chat_model", DEFAULT_CHAT_MODEL),
            embedding_model=data.get("embedding_model", DEFAULT_EMBEDDING_MODEL),
            timeout_s=data.get("timeout_s", DEFAULT_TIMEOUT_S),
            max_context_chars=data.get("max_context_chars", DEFAULT_MAX_CONTEXT_CHARS),
        )


def load_ai_config(path: Path | str | None = None) -> AiConfig:
    """读配置；文件缺失 / 损坏 / 字段非法都回默认值，**从不抛异常**。

    Args:
        path: 配置文件路径；``None`` 用默认位置。

    Returns:
        :class:`AiConfig`（默认 ``enabled=False``）。
    """
    target = resolve_ai_config_path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return AiConfig()
    except (OSError, ValueError) as err:
        LOGGER.warning("AI 配置读取失败，改用默认值（%s）：%s", target, err)
        return AiConfig()
    try:
        return AiConfig.from_dict(raw)
    except (TypeError, ValueError) as err:  # pydantic 校验异常也是 ValueError 子类
        LOGGER.warning("AI 配置字段非法，改用默认值（%s）：%s", target, err)
        return AiConfig()


def save_ai_config(config: AiConfig, path: Path | str | None = None) -> bool:
    """原子写配置（先写临时文件再 replace）；失败只警告并返回 ``False``。

    Args:
        config: 要保存的配置。
        path: 配置文件路径；``None`` 用默认位置。

    Returns:
        ``True`` 表示写入成功。
    """
    target = resolve_ai_config_path(path)
    payload = json.dumps(config.to_dict(), ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f"{target.name}.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(target)
    except OSError as err:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        LOGGER.warning("AI 配置写入失败（%s）：%s", target, err)
        return False
    return True

