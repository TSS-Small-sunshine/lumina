"""pytest 统一配置：共享 fixture 与 marker 注册（需求「可测试」）。

约定：
* 单测默认全部是**纯函数/数据契约**级，不碰浏览器、不联网；
* 需要真浏览器/网络的用例统一打 ``@pytest.mark.integration``（本地默认不跑）；
* 事件相关的用例优先用 :class:`core.events.MemorySink` 断言，不要自己攒 list。
"""

from __future__ import annotations

import pytest

from core.events import MemorySink


def pytest_configure(config: pytest.Config) -> None:
    """注册自定义 marker，避免 ``-W error`` 或严格模式下报 unknown marker。"""
    config.addinivalue_line("markers", "unit: 纯函数 / 数据契约单测（无 IO、无浏览器）")
    config.addinivalue_line("markers", "integration: 需要真实浏览器或网络的用例（本地默认不跑）")


@pytest.fixture
def event_sink() -> MemorySink:
    """事件收集器：断言内核发了哪些事件、顺序如何。"""
    return MemorySink()


@pytest.fixture
def sample_events() -> list[dict[str, object]]:
    """最小事件样例（JSONL 一行一条），供序列化/反序列化用例复用。"""
    return [
        {"kind": "session.started", "session_id": "s1", "browser": "msedge"},
        {"kind": "auth.probe", "valid": True},
        {"kind": "lesson.start", "lesson_index": 0, "lesson_title": "1.1 绪论"},
    ]
