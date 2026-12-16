"""运行日志：把 core.* 的 INFO 日志同时写到控制台与文件（CLI 的 run.log / GUI 每轮一份）。

为什么需要：倍速/自愈/人工等待这些**关键诊断只走 LOGGER**（core 层不 print），
而 CLI 之前没配置 logging，INFO 全被丢弃 —— 真机跑完看不到 rate=1.80 这类行，
无法判断倍速到底有没有生效。

GUI（F4）每次 run / refresh_session 都经 :func:`setup_logging` 落 ``logs/run-<ts>.log``：
控制台只打 message（干净），文件带时间戳与级别（可回看）；并用 :func:`prune_log_files`
只留最近 N 份（默认 20）。

R-11：``force=True`` 换 handler 前先 flush + close 旧 handler，不把旧文件流留在 Windows
上锁住；:func:`close_logging` 供一轮结束 / 进程退出时收尾 —— 只关 :func:`setup_logging`
装上的 handler，不碰调用方自己的 logging 配置。
"""

from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Final

__all__ = [
    "CONSOLE_FORMAT",
    "DEFAULT_KEEP_LOGS",
    "FILE_FORMAT",
    "close_handler",
    "close_logging",
    "prune_log_files",
    "setup_logging",
]

CONSOLE_FORMAT = "%(message)s"
FILE_FORMAT = "%(asctime)s %(levelname)-7s %(name)s:%(lineno)d | %(message)s"
#: 每类日志默认保留的最近份数（run-*.log 与 events-*.jsonl 各自计数）。
DEFAULT_KEEP_LOGS: Final = 20

#: setup_logging 装上、由 close_logging 负责收尾的 handler（不碰调用方自己的 handler）。
_MANAGED_HANDLERS: list[logging.Handler] = []

LOGGER = logging.getLogger(__name__)


def close_handler(handler: logging.Handler) -> None:
    """flush + close 单个 handler；收尾路径里的任何异常都吞掉（不能把程序弄崩）。"""
    with contextlib.suppress(Exception):
        handler.flush()
    with contextlib.suppress(Exception):
        handler.close()


def close_logging(handlers: Iterable[logging.Handler] | None = None) -> None:
    """flush、关闭并移除 handler（重复调用安全）。

    Args:
        handlers: 只关这些 handler；省略时关 :func:`setup_logging` 装上的全部
            （进程退出 / 一轮运行结束用）。测试或嵌入方自己的 handler 不会被误关。
    """
    root = logging.getLogger()
    targets = list(_MANAGED_HANDLERS) if handlers is None else list(handlers)
    for handler in targets:
        with contextlib.suppress(ValueError):
            _MANAGED_HANDLERS.remove(handler)
        if handler in root.handlers:
            root.removeHandler(handler)
        close_handler(handler)


def _path_identity(path: Path) -> str:
    """比较路径身份用：尽量 resolve（大小写 / 相对路径归一），失败退回 absolute。"""
    try:
        return str(path.resolve())
    except OSError:
        return str(path.absolute())


def prune_log_files(
    directory: Path | str,
    pattern: str,
    keep: int = DEFAULT_KEEP_LOGS,
    *,
    protect: Iterable[Path | str] = (),
) -> list[Path]:
    """轮转：按修改时间保留最近 ``keep`` 份匹配文件，删除更旧的（返回被删路径）。

    Args:
        directory: 日志目录（不存在 / 读不了时直接返回空）。
        pattern: 文件名 glob，如 ``run-*.log`` 或 ``events-*.jsonl``。
        keep: 最多保留份数；``<= 0`` 时不删除（防误删）。
        protect: 本轮的当前文件；即使 mtime 相同也绝不删除。
    """
    if keep <= 0:
        return []
    root = Path(directory)
    try:
        files = [path for path in root.glob(pattern) if path.is_file()]
    except OSError:
        return []
    protected = {_path_identity(Path(path)) for path in protect}

    def _sort_key(path: Path) -> tuple[int, str]:
        try:
            return (path.stat().st_mtime_ns, path.name)
        except OSError:
            return (0, path.name)

    files.sort(key=_sort_key)
    removed: list[Path] = []
    for candidate in list(files):
        if len(files) <= keep:
            break
        if _path_identity(candidate) in protected:
            continue
        try:
            candidate.unlink()
        except OSError as err:
            LOGGER.warning("清理旧日志失败（%s）：%s", candidate, err)
            continue
        files.remove(candidate)
        removed.append(candidate)
    return removed


def setup_logging(
    log_path: Path | str | None = None,
    level: str = "INFO",
    *,
    console: bool = True,
    force: bool = True,
) -> logging.Logger:
    """配置 root logger：控制台 + 文件（log_path 为 None 时只配控制台）。

    Args:
        log_path: 文件日志路径；父目录不存在会创建。``None`` = 不写文件。
        level: root / 控制台级别（文件 handler 固定 DEBUG，最终仍受 root 级别约束）。
        console: 是否加控制台 handler（格式只打 message）。
        force: 先移除并 close 现有 root handler（R-11：旧 FileHandler 流必须关）；
            ``False`` 时追加 handler（GUI 每轮只增删自己的那份，不碰调用方配置）。

    Returns:
        配置好的 root logger（控制台 / 文件 handler 共用）。
    """
    resolved_level = getattr(logging, str(level).upper(), logging.INFO)
    root = logging.getLogger()

    # 先把新 handler 都建好：文件打不开时直接抛 OSError，不破坏旧配置。
    handlers: list[logging.Handler] = []
    if console:
        stream = logging.StreamHandler(stream=sys.stderr)
        stream.setLevel(resolved_level)
        stream.setFormatter(logging.Formatter(CONSOLE_FORMAT))
        handlers.append(stream)

    if log_path is not None:
        target = Path(log_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(target, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter(FILE_FORMAT))
        handlers.append(file_handler)

    if force:
        for existing in list(root.handlers):
            root.removeHandler(existing)
            close_handler(existing)
        _MANAGED_HANDLERS.clear()

    root.setLevel(resolved_level)
    for handler in handlers:
        root.addHandler(handler)
        _MANAGED_HANDLERS.append(handler)

    logging.getLogger("asyncio").setLevel(logging.WARNING)
    return root
