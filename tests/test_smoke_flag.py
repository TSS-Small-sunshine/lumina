"""T33 ``--smoke`` 自检入口：参数解析、退出码与离屏约定。

分两层验证：

* 纯逻辑层（假 ``QApplication`` / 假窗口）：参数怎么解析、成功打印 ``SMOKE OK`` 并退出码 0、
  异常与截图失败退出码 1、``QT_QPA_PLATFORM`` 只在没设时才补 ``offscreen``；
* 端到端一条：真起一个 Python 进程跑 ``python -m app.main --smoke --shot``，验整条链路
  （参数 → 环境变量 → 真 Qt 离屏 → 截图）。窗口化的 exe 没有控制台，由
  ``scripts/build_app.py`` 的冒烟步骤再验一遍（结论落在 ``logs/smoke.log``）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import main as app_main


class _FakePixmap:
    """假的 QPixmap：``save()`` 真往磁盘写几个字节，够断言「截图非空」。"""

    def __init__(self, *, ok: bool = True) -> None:
        self._ok = ok

    def save(self, path: str) -> bool:
        if not self._ok:
            return False
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nsmoke")
        return True


class _FakeWindow:
    """假主窗口：记下有没有 show / close，``fail_show`` 用来模拟启动失败。"""

    def __init__(self, *, save_ok: bool = True, fail_show: bool = False) -> None:
        self._save_ok = save_ok
        self._fail_show = fail_show
        self.shown = False
        self.closed = False

    def show(self) -> None:
        if self._fail_show:
            raise RuntimeError("窗口起不来")
        self.shown = True

    def grab(self) -> _FakePixmap:
        return _FakePixmap(ok=self._save_ok)

    def close(self) -> None:
        self.closed = True


class _FakeQtApp:
    """假 QApplication 实例：数 ``processEvents`` 被调了几次。"""

    def __init__(self) -> None:
        self.events = 0

    def processEvents(self) -> None:
        self.events += 1


class _FakeApplication:
    """假的 ``QApplication``：只提供 ``instance()``，测试里不真起 Qt。"""

    @classmethod
    def instance(cls) -> _FakeQtApp:
        return _FakeQtApp()


@pytest.fixture(autouse=True)
def _clear_qt_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """``run_smoke`` 会往环境里写 ``QT_QPA_PLATFORM`` / ``QT_QPA_FONTDIR``：用例前清掉、结束后还原。"""
    monkeypatch.delitem(os.environ, "QT_QPA_PLATFORM", raising=False)
    monkeypatch.delitem(os.environ, "QT_QPA_FONTDIR", raising=False)


def test_parse_defaults() -> None:
    """不带参数 = 正常启动界面，不是自检。"""
    args = app_main.parse_args([])
    assert args.smoke is False
    assert args.shot is None


def test_parse_smoke_only() -> None:
    """只给 ``--smoke``：自检、不截图。"""
    args = app_main.parse_args(["--smoke"])
    assert args.smoke is True
    assert args.shot is None


def test_parse_smoke_with_shot_path() -> None:
    """``--shot out.png``：截图路径按原样带出来。"""
    args = app_main.parse_args(["--smoke", "--shot", "out.png"])
    assert args.smoke is True
    assert args.shot == "out.png"


def test_parse_shot_without_value_uses_default_name() -> None:
    """``--shot`` 后面不跟文件名也能用（走默认名）。"""
    assert app_main.parse_args(["--smoke", "--shot"]).shot == app_main.DEFAULT_SHOT


def test_main_dispatches_smoke(monkeypatch: pytest.MonkeyPatch) -> None:
    """``main`` 只负责分派：``--smoke`` 时调 ``run_smoke(shot)`` 并把退出码原样返回。"""
    seen: list[str | None] = []

    def fake_run_smoke(shot: str | None = None) -> int:
        seen.append(shot)
        return 0

    monkeypatch.setattr(app_main, "run_smoke", fake_run_smoke)

    assert app_main.main(["--smoke", "--shot", "x.png"]) == 0
    assert seen == ["x.png"]
    assert app_main.main(["--smoke"]) == 0
    assert seen == ["x.png", None]


def test_run_smoke_ok_prints_marker(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """成功路径：退出码 0、打印 ``SMOKE OK``、窗口 show 过也 close 过、平台被置成离屏。"""
    monkeypatch.setattr(app_main, "QApplication", _FakeApplication)
    window = _FakeWindow()

    assert app_main.run_smoke(window_factory=lambda: window) == 0

    captured = capsys.readouterr()
    assert app_main.SMOKE_OK in captured.out
    assert window.shown is True
    assert window.closed is True
    assert os.environ["QT_QPA_PLATFORM"] == app_main.OFFSCREEN_PLATFORM


def test_run_smoke_keeps_preset_platform(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """已经指定了平台插件（比如 ``minimal``）就不要覆盖用户的选择。"""
    monkeypatch.setitem(os.environ, "QT_QPA_PLATFORM", "minimal")
    monkeypatch.setattr(app_main, "QApplication", _FakeApplication)

    assert app_main.run_smoke(window_factory=_FakeWindow) == 0

    capsys.readouterr()
    assert os.environ["QT_QPA_PLATFORM"] == "minimal"


def test_run_smoke_points_fonts_at_system_dir(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """离屏平台没有字体库：自检指向系统字体目录，截图里的文字才不是方块。"""
    monkeypatch.setattr(app_main, "QApplication", _FakeApplication)

    assert app_main.run_smoke(window_factory=_FakeWindow) == 0

    capsys.readouterr()
    fonts = os.environ.get("QT_QPA_FONTDIR")
    if (Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts").is_dir():
        assert fonts and Path(fonts).is_dir()
    else:  # 非 Windows / 精简系统：不设也不该报错
        assert fonts is None


def test_run_smoke_keeps_preset_font_dir(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """用户显式指定了字体目录就别覆盖。"""
    monkeypatch.setitem(os.environ, "QT_QPA_FONTDIR", "D:/fonts")
    monkeypatch.setattr(app_main, "QApplication", _FakeApplication)

    assert app_main.run_smoke(window_factory=_FakeWindow) == 0

    capsys.readouterr()
    assert os.environ["QT_QPA_FONTDIR"] == "D:/fonts"


def test_run_smoke_writes_shot(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """带 ``--shot``：截图确实落盘且非空（父目录不存在也会建出来）。"""
    monkeypatch.setattr(app_main, "QApplication", _FakeApplication)
    shot = tmp_path / "shot" / "smoke.png"

    assert app_main.run_smoke(shot, window_factory=_FakeWindow) == 0

    capsys.readouterr()
    assert shot.stat().st_size > 0


def test_run_smoke_failure_returns_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """窗口起不来：打印 traceback、返回 1、绝不打印 ``SMOKE OK``。"""
    monkeypatch.setattr(app_main, "QApplication", _FakeApplication)

    assert app_main.run_smoke(window_factory=lambda: _FakeWindow(fail_show=True)) == 1

    captured = capsys.readouterr()
    assert app_main.SMOKE_OK not in captured.out
    assert "Traceback" in captured.err
    assert "窗口起不来" in captured.err


def test_run_smoke_shot_failure_returns_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """截图保存失败也算自检失败（不能「截图没成却报 OK」）。"""
    monkeypatch.setattr(app_main, "QApplication", _FakeApplication)

    rc = app_main.run_smoke(tmp_path / "smoke.png", window_factory=lambda: _FakeWindow(save_ok=False))

    captured = capsys.readouterr()
    assert rc == 1
    assert app_main.SMOKE_OK not in captured.out
    assert "截图" in captured.err


def test_smoke_runs_offscreen_in_real_process(tmp_path: Path) -> None:
    """端到端：真起一个 Python 进程跑 ``--smoke``（离屏），验退出码、标记与截图。"""
    repo = Path(__file__).resolve().parents[1]
    shot = tmp_path / "smoke.png"
    env = {key: value for key, value in os.environ.items() if key != "QT_QPA_PLATFORM"}

    result = subprocess.run(
        [sys.executable, "-m", "app.main", "--smoke", "--shot", str(shot)],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert result.returncode == 0, result.stderr
    assert app_main.SMOKE_OK in (result.stdout + result.stderr)
    assert shot.stat().st_size > 0
