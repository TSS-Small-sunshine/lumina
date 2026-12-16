"""后台任务线程（T32）：资料入库、问答 / 连通性探测都在子线程跑，UI 全程不阻塞。

三件后台活共用同一套模式，集中在本模块：

* :class:`IngestWorker`：逐份解析入库。``LibraryIndex.add_document`` 要读盘 + 写 sqlite，
  PDF/Word 动辄几百毫秒，放主线程就是一次肉眼可见的卡顿；每成功一份发一条 ``added``，
  失败发 ``failed_item``（带错误分类），最后 ``done(成功数, 失败数)``；
* :class:`AsyncWorker`：把一段协程丢进线程跑（``asyncio.run``），成功 ``done(结果)``，
  失败 ``failed(错误分类, 人话消息)``。问答与「测试连接」都用它，页面不需要碰 asyncio；
* 两个分类助手：:func:`classify_library_error`（缺解析器 / 文件坏了 / 其它）与
  :func:`classify_ai_error`（密钥 / 限流 / 网络 / 响应）。错误**分类**在这里定，**文案**
  由页面拼（同一个错误在资料页和设置页的语气不一样）。

线程约定（与 :mod:`app.runner_worker` 一致）：worker 由页面创建并持有引用，信号从子线程
发出、Qt 自动排队回主线程；页面永不 ``wait()`` 死等，也绝不在子线程里碰控件。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from PySide6.QtCore import QObject, QThread, Signal

from core.ai.client import (
    AiAuthError,
    AiError,
    AiNetworkError,
    AiRateLimitError,
    AiResponseError,
)
from core.library import LibraryIndex, MissingParserError, ParseError

__all__ = [
    "AI_ERROR_AUTH",
    "AI_ERROR_NETWORK",
    "AI_ERROR_RATE_LIMIT",
    "AI_ERROR_RESPONSE",
    "AI_ERROR_UNKNOWN",
    "LIB_ERROR_MISSING_PARSER",
    "LIB_ERROR_OTHER",
    "LIB_ERROR_PARSE",
    "AsyncWorker",
    "IngestFailure",
    "IngestWorker",
    "classify_ai_error",
    "classify_library_error",
    "missing_parser_hint",
]

LOGGER = logging.getLogger(__name__)

#: 入库错误分类：缺可选解析器（装个包就能解决）。
LIB_ERROR_MISSING_PARSER: Final = "missing_parser"
#: 入库错误分类：文件本身坏了 / 读不出来。
LIB_ERROR_PARSE: Final = "parse"
#: 入库错误分类：其它（磁盘满、库损坏…）。
LIB_ERROR_OTHER: Final = "other"

#: 问答错误分类：密钥问题（401/403）。
AI_ERROR_AUTH: Final = "auth"
#: 问答错误分类：限流（429，重试后仍失败）。
AI_ERROR_RATE_LIMIT: Final = "rate_limit"
#: 问答错误分类：网络 / 超时 / 5xx。
AI_ERROR_NETWORK: Final = "network"
#: 问答错误分类：响应格式不对或回复为空。
AI_ERROR_RESPONSE: Final = "response"
#: 问答错误分类：认不出的异常。
AI_ERROR_UNKNOWN: Final = "unknown"

#: 从「缺少可选依赖 pypdf」这类内核消息里捞 pip 包名（提示用户 ``uv add`` 什么）。
_PACKAGE_RE: Final = re.compile(r"uv add ([A-Za-z0-9_.\-]+)")


@dataclass(frozen=True, slots=True)
class IngestFailure:
    """一份资料入库失败的结果（跨线程传给 UI 的值对象）。

    Attributes:
        path: 出问题的文件路径（原样，UI 用它显示文件名）。
        kind: 错误分类，取值见 ``LIB_ERROR_*``。
        message: 内核给的原始错误消息（已含安装提示 / 解析失败原因）。
    """

    path: str
    kind: str
    message: str


def missing_parser_hint(message: str) -> str:
    """从内核的「缺少可选依赖」消息里拼一句安装提示（附具体包名）。

    Args:
        message: ``MissingParserError`` 的消息（形如「缺少可选依赖 pypdf……安装：uv add pypdf」）。

    Returns:
        可展示的提示；认不出包名时给一份通用清单（三种可选依赖都写上，不让用户猜）。
    """
    match = _PACKAGE_RE.search(message or "")
    if match:
        return f"需要安装解析器：uv add {match.group(1)}"
    return "需要安装解析器：uv add pypdf（Word 用 python-docx，PPT 用 python-pptx）"


def classify_library_error(err: BaseException) -> tuple[str, str]:
    """入库异常 → ``(分类, 消息)``：缺解析器 / 文件无法解析 / 资料库不可用。

    Args:
        err: 入库时抛出的异常。

    Returns:
        错误分类与**可直接展示**的原因（缺解析器时是「uv add 包名」那句）。
    """
    if isinstance(err, MissingParserError):
        return LIB_ERROR_MISSING_PARSER, missing_parser_hint(str(err))
    if isinstance(err, ParseError):
        detail = str(err).strip()
        return LIB_ERROR_PARSE, f"文件无法解析：{detail}" if detail else "文件无法解析"
    detail = str(err).strip()
    return LIB_ERROR_OTHER, f"资料库不可用：{detail}" if detail else "资料库不可用"


def classify_ai_error(err: BaseException) -> tuple[str, str]:
    """AI 调用异常 → ``(分类, 人话建议)``：密钥 / 限流 / 网络 / 响应格式 / 其它。

    Args:
        err: 调用 ``core.ai`` 时抛出的异常。

    Returns:
        分类键与一句「下一步怎么办」（页面直接展示，不再二次加工）。
    """
    if isinstance(err, AiAuthError):
        return AI_ERROR_AUTH, f"检查密钥：{err}"
    if isinstance(err, AiRateLimitError):
        return AI_ERROR_RATE_LIMIT, f"稍后再试：{err}"
    if isinstance(err, AiNetworkError):
        return AI_ERROR_NETWORK, f"检查网络：{err}"
    if isinstance(err, AiResponseError):
        return AI_ERROR_RESPONSE, f"换模型：{err}"
    if isinstance(err, AiError):
        return AI_ERROR_UNKNOWN, f"AI 调用失败：{err}"
    detail = str(err).strip()
    return AI_ERROR_UNKNOWN, f"问答失败：{type(err).__name__}: {detail}"


class IngestWorker(QThread):
    """把一批文件逐个解析入库（串行：写库只在一条路径上发生，见 LibraryIndex 的说明）。

    用法（页面侧）::

        worker = IngestWorker(index, paths, parent=self)
        worker.progress.connect(self._on_ingest_progress)
        worker.done.connect(self._on_ingest_done)
        worker.start()

    信号全部从工作线程发出：``progress(第几份, 总数, 文件名)`` 只是进度提示，
    ``added(Document)`` / ``failed_item(IngestFailure)`` 是逐份结果，``done(成功, 失败)`` 收尾。
    """

    #: 处理到第几份 / 共几份 / 当前文件名（1 起，便于显示「2/5」）
    progress = Signal(int, int, str)
    #: 一份资料入库成功（载荷是 :class:`core.library.Document`）
    added = Signal(object)
    #: 一份资料入库失败（载荷是 :class:`IngestFailure`）
    failed_item = Signal(object)
    #: 全部处理完：成功份数 / 失败份数
    done = Signal(int, int)

    def __init__(
        self,
        index: LibraryIndex,
        paths: Sequence[Path | str],
        parent: QObject | None = None,
    ) -> None:
        """保存资料库与待入库路径（构造时**不**碰磁盘，``start()`` 之后才解析）。"""
        super().__init__(parent)
        self._index = index
        self._paths: tuple[Path | str, ...] = tuple(paths)

    def run(self) -> None:
        """线程入口：逐份入库，单份失败只记一条、不中断整批。"""
        total = len(self._paths)
        added = 0
        failed = 0
        for position, path in enumerate(self._paths, start=1):
            name = Path(str(path)).name or str(path)
            self.progress.emit(position, total, name)
            try:
                document = self._index.add_document(path)
            except Exception as err:  # noqa: BLE001 - 单份失败不能拖垮整批
                kind, message = classify_library_error(err)
                LOGGER.warning("资料入库失败（%s）：%s", name, message)
                failed += 1
                self.failed_item.emit(IngestFailure(path=str(path), kind=kind, message=message))
                continue
            added += 1
            self.added.emit(document)
        self.done.emit(added, failed)


class AsyncWorker(QThread):
    """在子线程里跑一段协程（``asyncio.run``），结果 / 异常用信号回主线程。

    为什么不让页面自己 ``asyncio.run``：那会把主线程的 Qt 事件循环堵住（回答一次要等
    好几秒，窗口直接假死）。这里换个线程跑完再排队回来，UI 一秒都不停。

    用法::

        worker = AsyncWorker(lambda: answer(question, index, config), parent=self)
        worker.done.connect(self._render_answer)
        worker.failed.connect(self._show_error)
        worker.start()
    """

    #: 协程正常返回（载荷是协程的返回值，问答时是 ``RagAnswer``）
    done = Signal(object)
    #: 协程抛异常：错误分类（见 ``AI_ERROR_*``）+ 人话消息
    failed = Signal(str, str)

    def __init__(
        self,
        coro_factory: Callable[[], Awaitable[object]],
        parent: QObject | None = None,
    ) -> None:
        """``coro_factory`` 必须返回**新的**协程对象（每次 ``run`` 调一次）。"""
        super().__init__(parent)
        self._coro_factory = coro_factory

    def run(self) -> None:
        """线程入口：建独立 loop 跑完协程，成功 / 失败各发一个信号。"""
        try:
            result = asyncio.run(self._coro_factory())
        except Exception as err:  # noqa: BLE001 - 任何失败都转成分类消息，不炸线程
            kind, message = classify_ai_error(err)
            LOGGER.warning("后台异步任务失败（%s）：%s", kind, message)
            self.failed.emit(kind, message)
            return
        self.done.emit(result)
