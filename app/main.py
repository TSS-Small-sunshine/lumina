"""拾光 Lumina 入口：启动 QApplication 与主窗口。

两种跑法：

* 正常启动：``python -m app.main``，或双击打包出来的 ``Lumina.exe``——建 QApplication、
  显窗口、进事件循环；
* 离屏自检（T33）：``python -m app.main --smoke [--shot out.png]``——没设
  ``QT_QPA_PLATFORM`` 时强制 ``offscreen``，构造主窗口、跑几轮 ``processEvents``、
  可选 ``grab()`` 截图，打印 ``SMOKE OK`` 后退出码 0；任何异常打印 traceback 并退出码 1。

自检**不联网、不启动浏览器、不读账号**：它只证明「打包产物里 Qt 平台插件、
qfluentwidgets 资源、``resources/qss`` 模板都找得到，五页能装配起来」。窗口化的 exe 没有
控制台（``sys.stdout is None``），所以自检会把 stdout/stderr 接到 ``logs/smoke.log``，
构建脚本按它判断成功与否（``scripts/build_app.py`` 与 ``docs/打包.md`` 同一条命令）。
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import traceback
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, Any, Final

from PySide6.QtWidgets import QApplication

from app.main_window import APP_TITLE, MainWindow
from app.paths import log_dir
from core.run_logging import close_logging

#: 自检通过时打印的标记串（构建脚本按它判成功，改文案要同步改 docs/打包.md）。
SMOKE_OK: Final = "SMOKE OK"
#: ``--shot`` 不带文件名时的默认截图名。
DEFAULT_SHOT: Final = "lumina-smoke.png"
#: 自检里跑几轮事件循环（够布局、QSS 套用与首帧绘制落地，再多纯属浪费时间）。
SMOKE_PASSES: Final = 8
#: 离屏平台插件名（无显示器 / CI / 打包冒烟都靠它）。
OFFSCREEN_PLATFORM: Final = "offscreen"
#: 窗口化产物自检日志的文件名（落在 ``logs/`` 下）。
SMOKE_LOG_NAME: Final = "smoke.log"


def build_parser() -> argparse.ArgumentParser:
    """命令行参数：不带参数=正常启动，``--smoke`` 走离屏自检。"""
    parser = argparse.ArgumentParser(prog="lumina", description=f"{APP_TITLE} 启动入口")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="离屏自检：构造主窗口、跑几轮事件循环后退出（不联网、不起浏览器）",
    )
    parser.add_argument(
        "--shot",
        nargs="?",
        const=DEFAULT_SHOT,
        default=None,
        metavar="PNG",
        help=f"配合 --smoke 把主窗口截图存成 PNG（省略文件名时用 {DEFAULT_SHOT}）",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """解析参数；``argv`` 省略时用 ``sys.argv[1:]``（测试直接传列表更省事）。"""
    return build_parser().parse_args(list(sys.argv[1:]) if argv is None else list(argv))


def _force_offscreen() -> None:
    """没设 ``QT_QPA_PLATFORM`` 时强制离屏；已设就尊重原值（比如 ``minimal``）。"""
    os.environ.setdefault("QT_QPA_PLATFORM", OFFSCREEN_PLATFORM)
    _point_fonts_at_system_dir()


def _point_fonts_at_system_dir() -> None:
    """离屏平台默认没有字体库（截图上的文字会全变成方块）：指向系统字体目录。

    只在「确实是离屏」且用户没显式设 ``QT_QPA_FONTDIR`` 时补；找不到字体目录
    （非 Windows / 精简系统）就什么都不做，自检照样能跑，只是截图里的文字可能不显示。
    """
    if os.environ.get("QT_QPA_PLATFORM") != OFFSCREEN_PLATFORM:
        return
    if os.environ.get("QT_QPA_FONTDIR"):
        return
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if fonts.is_dir():
        os.environ["QT_QPA_FONTDIR"] = str(fonts)


def _attach_smoke_log() -> IO[str] | None:
    """窗口化 exe 没有控制台时，把 stdout/stderr 接到 ``logs/smoke.log``。

    有控制台（源码运行 / 命令行）就原样返回 ``None``，结论仍打在屏幕上；打包出来的
    windowed 产物 ``sys.stdout is None``，不接一份文件的话「SMOKE OK」根本无处可查。

    Returns:
        打开的日志文件（调用方负责关闭）；不需要或打不开时为 ``None``。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return None
    try:
        target = log_dir() / SMOKE_LOG_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        handle = target.open("w", encoding="utf-8")
    except OSError:
        return None
    sys.stdout = handle
    sys.stderr = handle
    return handle


def run_smoke(
    shot: str | Path | None = None,
    *,
    window_factory: Callable[[], Any] | None = None,
) -> int:
    """离屏自检：建窗口 → show → 跑事件 → 可选截图 → 打印 :data:`SMOKE_OK`。

    Args:
        shot: 截图落盘路径；``None`` 表示只验证窗口能起来、不截图。
        window_factory: 只给测试注入假窗口用；省略时构造真的 :class:`MainWindow`
            （``mica=False``：离屏没有 DWM，毛玻璃会退化成白块，截图不可用）。

    Returns:
        退出码：``0`` 成功；``1`` 失败（traceback 已打印）。
    """
    _force_offscreen()
    original_stdout, original_stderr = sys.stdout, sys.stderr
    log_handle = _attach_smoke_log()
    code = 0
    try:
        try:
            app = QApplication.instance() or QApplication(sys.argv[:1])
            window = MainWindow(mica=False) if window_factory is None else window_factory()
            window.show()
            for _ in range(SMOKE_PASSES):
                app.processEvents()
            if shot is not None:
                target = Path(str(shot))
                target.parent.mkdir(parents=True, exist_ok=True)
                if not window.grab().save(str(target)):
                    raise RuntimeError(f"主窗口截图保存失败：{target}")
            window.close()
            app.processEvents()
        except Exception:
            traceback.print_exc()
            code = 1
        else:
            print(SMOKE_OK)
    finally:
        # 窗口化 exe 的 stdout/stderr 被接到 logs/smoke.log：打印完结论后 flush + close，
        # 再把流还原，别把已关闭的句柄留给同一进程里的下一次调用（F4 / R-11）。
        if log_handle is not None:
            with contextlib.suppress(OSError, ValueError):
                log_handle.flush()
            with contextlib.suppress(OSError, ValueError):
                log_handle.close()
            if sys.stdout is log_handle:
                sys.stdout = original_stdout
            if sys.stderr is log_handle:
                sys.stderr = original_stderr
    return code


def main(argv: Sequence[str] | None = None) -> int:
    """入口：``--smoke`` 走离屏自检，否则起正常界面并进事件循环（退出时关日志 handler）。"""
    args = parse_args(argv)
    try:
        if args.smoke:
            return run_smoke(args.shot)

        app = QApplication(sys.argv)
        app.setApplicationName(APP_TITLE)

        window = MainWindow()
        window.show()

        return app.exec()
    finally:
        # 最后一道保险：正常退出时把 setup_logging 装上的 handler flush + close
        # （一轮运行结束时 RunnerWorker 已经自己关过，这里覆盖异常退出 / 未收尾的情况）。
        close_logging()


if __name__ == "__main__":
    sys.exit(main())
