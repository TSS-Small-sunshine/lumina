"""EventBus：内核事件 → UI 的 Qt Signal 桥（M3-a）。

线程模型（为什么这样就够）：

* 内核在 :class:`app.runner_worker.RunnerWorker` 的**子线程**里跑，只通过
  :class:`QtEventSink`（``core.events.EventSink`` 协议）投递事件；
* ``QtEventSink.emit`` 里就是 ``bus.event.emit(event)``。Qt 的 AutoConnection 会在
  「发射线程 ≠ 接收对象所属线程」时自动把调用**排队**到接收线程（运行页在主线程），
  所以 UI 回调永远跑在主线程，不需要自己再加锁或队列；
* 因此订阅方必须是 **QObject 的绑定方法**（运行页自己），才能拿到排队语义；
  测试里在主线程直接 ``bus.publish(...)`` 时是直连，断言立即生效。

事件对象本身是 ``core.events`` 的 frozen pydantic 模型（值对象），跨线程传递不需要拷贝。
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from PySide6.QtCore import QObject, Signal

from core.events import EventUnion

__all__ = ["EventBus", "QtEventSink"]

LOGGER = logging.getLogger(__name__)


class EventBus(QObject):
    """事件总线：一个 ``event`` 信号 + 订阅/退订入口。

    ``event`` 的载荷是 ``core.events.EventUnion`` 里的具体事件（``Signal(object)``，
    因为事件是普通 Python 对象、不是 Qt 元类型）。
    """

    #: 任意 ``core.events`` 事件（Signal(object)：pydantic 模型直接过）
    event = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._subscribers: int = 0

    def subscribe(self, callback: Callable[[object], None]) -> None:
        """订阅事件（``callback(event)``）；重复订阅会收到重复回调。

        传 QObject 的绑定方法时，对象销毁后 Qt 会自动断开，不用手动清理。
        """
        self.event.connect(callback)
        self._subscribers += 1

    def unsubscribe(self, callback: Callable[[object], None]) -> None:
        """退订（没订阅过、或已因对象销毁自动断开时静默忽略）。"""
        try:
            self.event.disconnect(callback)
        except (RuntimeError, TypeError):
            return
        self._subscribers = max(self._subscribers - 1, 0)

    def publish(self, event: EventUnion) -> None:
        """投递一个事件（等价于 ``event.emit``；串口/测试/主线程直接用这个）。"""
        self.event.emit(event)

    @property
    def subscriber_count(self) -> int:
        """当前订阅者数量（调试/测试用）。"""
        return self._subscribers


class QtEventSink:
    """``core.events.EventSink`` 的 Qt 实现：``emit`` → ``bus.event.emit``（跨线程自动排队）。

    内核（Runner / BrowserSession / learn_lesson）只认这个协议，不知道 Qt 的存在；
    测试可以换成 ``MemorySink``，窗口关闭后 ``emit`` 也不会把异常漏进内核。
    """

    __slots__ = ("_bus",)

    def __init__(self, bus: EventBus) -> None:
        self._bus = bus

    @property
    def bus(self) -> EventBus:
        """底层总线（测试断言用）。"""
        return self._bus

    def emit(self, event: EventUnion) -> None:
        """投递事件；总线已销毁等极端情况只记 warning，绝不让内核因此失败。"""
        try:
            self._bus.event.emit(event)
        except RuntimeError as err:
            LOGGER.warning("投递事件 %s 失败（总线已销毁？）：%s", getattr(event, "kind", "?"), err)
