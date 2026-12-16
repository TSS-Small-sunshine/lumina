"""运行日志：把 core.* 的 INFO 日志同时写到控制台与 run.log。

为什么需要：倍速/自愈/人工等待这些**关键诊断只走 LOGGER**（core 层不 print），
而 CLI 之前没配置 logging，INFO 全被丢弃 —— 真机跑完看不到 rate=1.80 这类行，
无法判断倍速到底有没有生效。

控制台只打 message（干净），文件带时间戳与级别（可回看）。
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

__all__ = ["setup_logging"]

CONSOLE_FORMAT = "%(message)s"
FILE_FORMAT = "%(asctime)s %(levelname)-7s %(name)s:%(lineno)d | %(message)s"


def setup_logging(
    log_path: Path | str | None = None,
    level: str = "INFO",
    *,
    console: bool = True,
    force: bool = True,
) -> logging.Logger:
    """配置 root logger：控制台 + 文件（log_path 为 None 时只配控制台）。"""
    resolved_level = getattr(logging, str(level).upper(), logging.INFO)
    root = logging.getLogger()
    if force:
        for handler in list(root.handlers):
            root.removeHandler(handler)
    root.setLevel(resolved_level)

    if console:
        stream = logging.StreamHandler(stream=sys.stderr)
        stream.setLevel(resolved_level)
        stream.setFormatter(logging.Formatter(CONSOLE_FORMAT))
        root.addHandler(stream)

    if log_path is not None:
        target = Path(log_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(target, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter(FILE_FORMAT))
        root.addHandler(file_handler)

    logging.getLogger("asyncio").setLevel(logging.WARNING)
    return root
