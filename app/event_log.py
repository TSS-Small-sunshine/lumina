"""事件 JSONL 落盘与 sink 组合（F4，审计 P0-3 / UI-07）。

为什么：GUI 以前只把事件发给 QtEventSink（内存里的信号），``logs/`` 永远为空 ——
诊断包没有日志、崩溃后无据可查。这里补上两块：

* :class:`EventLogSink`：实现 ``core.events.EventSink``，一条事件一行 ``to_jsonl``，
  追加写进 ``logs/events-<ts>.jsonl``，每次写完立即 flush；
* :class:`CompositeSink`：把同一事件分发给多个 sink（事件文件 + Qt 总线），
  任何一个 sink 出错只记 warning，不影响其它 sink，也不让内核收到异常。

事件文件名里的 ``<ts>`` 由 :func:`new_run_stamp` 生成，与同一轮 ``run-<ts>.log`` 共用，
诊断包按 ``logs/*.jsonl`` 的 glob 就能捡到它（见 app/diagnostics.py）。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from core.events import EventSink, EventUnion, to_jsonl

__all__ = ["CompositeSink", "EventLogSink", "new_run_stamp"]

LOGGER = logging.getLogger(__name__)


def new_run_stamp(directory: Path | str, *, now: datetime | None = None) -> str:
    """生成同一轮 ``run-<ts>.log`` / ``events-<ts>.jsonl`` 共用的时间戳。

    Args:
        directory: 日志目录。
        now: 注入当前时间（测试用）；省略取本机当前时间。

    Returns:
        形如 ``20261216-235959`` 的字符串；同一秒内已有文件时追加 ``-2`` / ``-3``……
    """
    root = Path(directory)
    moment = now if now is not None else datetime.now()
    base = moment.strftime("%Y%m%d-%H%M%S")
    stamp = base
    suffix = 2
    while (root / f"run-{stamp}.log").exists() or (root / f"events-{stamp}.jsonl").exists():
        stamp = f"{base}-{suffix}"
        suffix += 1
    return stamp


class EventLogSink:
    """``core.events.EventSink`` 的文件实现：逐行 JSONL 追加 + 每行 flush。

    线程安全：同一 sink 可能在 worker 线程与主线程并发 emit（事件通常只在 worker
    线程），写入用锁串行。构造失败（目录不可写）会抛 ``OSError``，由调用方决定降级。

    Args:
        path: JSONL 文件路径；父目录会自动创建，文件以追加模式打开。
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._closed = False
        self._count = 0
        self._last_error: str | None = None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self._path.open("a", encoding="utf-8", newline="\n")

    @property
    def path(self) -> Path:
        """日志文件路径。"""
        return self._path

    @property
    def closed(self) -> bool:
        """是否已经 close。"""
        return self._closed

    @property
    def count(self) -> int:
        """已成功写入的事件条数。"""
        return self._count

    @property
    def last_error(self) -> str | None:
        """最近一次写盘失败的原因（没失败过为 None）；测试 / 诊断用。"""
        return self._last_error

    def emit(self, event: EventUnion) -> None:
        """写一条事件并立刻 flush；已关闭或写失败只记 warning（不向内核抛）。"""
        with self._lock:
            if self._closed:
                LOGGER.warning("事件日志已关闭，丢弃事件：%s", getattr(event, "kind", "?"))
                return
            try:
                line = to_jsonl(event)
                self._handle.write(line + "\n")
                self._handle.flush()
            except Exception as err:  # noqa: BLE001 - sink 不能把异常漏进内核
                self._last_error = f"{type(err).__name__}: {err}"
                LOGGER.warning("写事件日志失败（%s）：%s", self._path, err)
                return
            self._count += 1

    def flush(self) -> None:
        """把缓冲刷到磁盘；已关闭时静默忽略。"""
        with self._lock:
            if self._closed:
                return
            try:
                self._handle.flush()
            except Exception as err:  # noqa: BLE001
                LOGGER.warning("flush 事件日志失败（%s）：%s", self._path, err)

    def close(self) -> None:
        """flush 并关闭文件（幂等）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._handle.flush()
            except Exception as err:  # noqa: BLE001
                LOGGER.warning("关闭前 flush 事件日志失败（%s）：%s", self._path, err)
            try:
                self._handle.close()
            except Exception as err:  # noqa: BLE001
                LOGGER.warning("关闭事件日志失败（%s）：%s", self._path, err)

    def __enter__(self) -> EventLogSink:
        """上下文管理入口（``with EventLogSink(path) as sink:``）。"""
        return self

    def __exit__(self, *_exc: object) -> None:
        """退出上下文时关闭文件。"""
        self.close()


class CompositeSink:
    """把事件依次分发给多个 sink；单个 sink 失败不影响其它 sink 与内核。

    Args:
        *sinks: 依次投递的 sink（例如 ``EventLogSink`` + ``QtEventSink``）；
            也可以只传一个 sink 序列。
    """

    def __init__(self, *sinks: EventSink | Iterable[EventSink]) -> None:
        if len(sinks) == 1 and not hasattr(sinks[0], "emit"):
            expanded = tuple(sinks[0])  # type: ignore[arg-type] - 单个 sink 序列
        else:
            expanded = tuple(sinks)  # type: ignore[arg-type] - 多个 sink
        self._sinks: tuple[EventSink, ...] = expanded
        self._closed = False

    @property
    def sinks(self) -> tuple[EventSink, ...]:
        """子 sink 列表（按投递顺序）。"""
        return self._sinks

    @property
    def closed(self) -> bool:
        """是否已经 close。"""
        return self._closed

    def emit(self, event: EventUnion) -> None:
        """按顺序投递给每个 sink；单个 sink 抛错只记 warning 并继续。"""
        if self._closed:
            LOGGER.warning("CompositeSink 已关闭，丢弃事件：%s", getattr(event, "kind", "?"))
            return
        for sink in self._sinks:
            try:
                sink.emit(event)
            except Exception as err:  # noqa: BLE001 - 一个 sink 坏了不能连累其他
                LOGGER.warning("事件 sink %s 投递失败（忽略）：%s", type(sink).__name__, err)

    def close(self) -> None:
        """关闭所有带 ``close()`` 的子 sink（幂等；没有 close 的如 QtEventSink 跳过）。"""
        if self._closed:
            return
        self._closed = True
        for sink in self._sinks:
            closer = getattr(sink, "close", None)
            if not callable(closer):
                continue
            try:
                closer()
            except Exception as err:  # noqa: BLE001
                LOGGER.warning("关闭事件 sink %s 失败（忽略）：%s", type(sink).__name__, err)
