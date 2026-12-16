"""worker 接线回归：未支持课型的可读文案 + quiz 归档路径走 userdata。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import paths
from app.runner_worker import RunnerWorker, RunnerWorkerError, _RunParams
from core.events import RunMode


class _MemorySink:
    """最小 EventSink 桩。"""

    def emit(self, event: object) -> None:
        pass


class _FakeRegistry:
    def ids(self) -> tuple[str, ...]:
        return ("wisdom",)

    def detect(self, url: str) -> None:
        return None

    def explain_unsupported(self, url: str) -> str:
        return "该课型暂不支持：翻转课（fusion）；当前仅支持：wisdom。"


def test_detect_adapter_explains_unsupported() -> None:
    worker = RunnerWorker(sink=_MemorySink(), registry_factory=_FakeRegistry)
    page = SimpleNamespace(url="https://example.com/anything")
    with pytest.raises(RunnerWorkerError, match="暂不支持"):
        worker._detect_adapter(page, "https://example.com/anything")


def test_build_runner_passes_userdata_quiz_archive(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(paths, "userdata_dir", lambda: tmp_path)
    adapter = SimpleNamespace(id="wisdom", display_name="智慧共享课")
    worker = RunnerWorker(sink=_MemorySink(), registry_factory=_FakeRegistry)
    params = _RunParams(
        course_url="https://example.com", rate=1.5, mute=True, max_lessons=0, mode=RunMode.LEARN
    )
    runner = worker._build_runner(page=SimpleNamespace(), adapter=adapter, params=params)
    assert runner._quiz_archive_path == tmp_path / "quiz-archive.jsonl"
