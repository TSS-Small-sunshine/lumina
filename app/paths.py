"""路径解析唯一入口（T33）：打包（PyInstaller）与源码运行两套目录约定都收在这里。

为什么单开一个模块：打包后 ``__file__`` 指向 PyInstaller 的运行时目录（onedir 下就是 exe 旁
的 ``_internal``，只读且随进程消失），而配置 / 历史 / 日志这些**运行期数据**必须落在用户
能写、且下次启动还在的地方。以前各模块各自 ``Path(__file__).parents[N] / "userdata"``，打包
后同一份数据会散成 ``_internal/userdata`` 与 ``exe 旁/userdata`` 两处。这里只回答三个问题：

* :func:`resource_dir`：**只读**资源（``resources/qss``、图标）在哪；
* :func:`userdata_dir`：**可写**运行期数据（``config.json`` / ``ai.json`` /
  ``history.json`` / ``library.db``）在哪；
* :func:`log_dir`：运行日志（``*.jsonl``）在哪（与 ``userdata/`` 同级）。

目录约定（``sys.frozen`` 是 PyInstaller 运行时打的标志）::

    场景        资源根                            用户数据
    源码运行    仓库根 resources/                  仓库根 userdata/（保持原有行为）
    打包运行    sys._MEIPASS（exe 旁 _internal）   exe 同目录 userdata/；不可写则
                                                %LOCALAPPDATA%\\Lumina\\userdata

「onedir + exe 同目录 userdata」是**便携**用法：解压到哪，数据就跟到哪；放进
``C:\\Program Files`` 这种只读目录时自动退到 ``%LOCALAPPDATA%``，不会出现「界面能开、
配置存不下」。判定可写要真落一个探测文件（Windows 上 ``os.access`` 对 ACL 不可信），所以
结果在进程内缓存；:func:`reset_cache` 留给测试伪造 ``sys.frozen`` 之后清缓存。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Final

__all__ = [
    "APP_DATA_NAME",
    "FROZEN_RESOURCE_ATTR",
    "LOG_DIR_NAME",
    "USERDATA_DIR_NAME",
    "app_root",
    "is_frozen",
    "log_dir",
    "reset_cache",
    "resource_dir",
    "userdata_dir",
]

#: 运行期数据目录名（源码运行时是仓库下的子目录，打包运行时是 exe 旁的子目录）。
USERDATA_DIR_NAME: Final = "userdata"
#: 运行日志目录名（与 ``userdata/`` 同级，保持 T30 以来的约定）。
LOG_DIR_NAME: Final = "logs"
#: 打包后回落目录用的应用名：``%LOCALAPPDATA%\\Lumina``。
APP_DATA_NAME: Final = "Lumina"
#: PyInstaller 注入的运行时资源目录属性（onedir 下就是 exe 旁的 ``_internal``）。
FROZEN_RESOURCE_ATTR: Final = "_MEIPASS"

#: 进程内路径缓存：判可写要落探测文件，不该每次调用都做一遍。
_CACHE: dict[str, Path] = {}


def is_frozen() -> bool:
    """当前进程是不是打包产物（PyInstaller 在运行时置 ``sys.frozen``）。"""
    return bool(getattr(sys, "frozen", False))


def reset_cache() -> None:
    """清空路径缓存。

    只在测试里用：伪造 ``sys.frozen`` / ``sys._MEIPASS`` / 环境变量之后必须清一次，
    否则拿到的是上一个场景解析出来的目录。
    """
    _CACHE.clear()


def _source_root() -> Path:
    """源码运行的仓库根（``app/paths.py`` 往上两级）。"""
    return Path(__file__).resolve().parents[1]


def _exe_dir() -> Path:
    """打包后可执行文件所在目录（onedir 下即 ``dist\\Lumina``）。"""
    return Path(sys.executable).resolve().parent


def _local_appdata() -> Path:
    """``%LOCALAPPDATA%``；环境变量被清掉时退回用户主目录下的默认位置，不抛异常。"""
    raw = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if raw:
        return Path(raw)
    return Path.home() / "AppData" / "Local"


def _is_writable(directory: Path) -> bool:
    """真的写一个探测文件来判断目录可写（``os.access`` 在 Windows 上看不出 ACL 拒绝）。

    Args:
        directory: 待判定的目录（不存在会尝试创建）。

    Returns:
        ``True`` 表示能把文件写进去；任何 ``OSError``（只读、被 ACL 拒绝、磁盘满）都算不可写。
    """
    probe = directory / f".lumina-write-probe-{os.getpid()}"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe.write_text("", encoding="utf-8")
    except OSError:
        return False
    try:
        probe.unlink(missing_ok=True)
    except OSError:
        pass
    return True


def app_root() -> Path:
    """可写数据的基目录：源码运行=仓库根，打包运行=exe 同目录（不可写则回落 LOCALAPPDATA）。"""
    cached = _CACHE.get("app_root")
    if cached is not None:
        return cached
    if not is_frozen():
        root = _source_root()
    else:
        exe_dir = _exe_dir()
        root = exe_dir if _is_writable(exe_dir) else _local_appdata() / APP_DATA_NAME
    _CACHE["app_root"] = root
    return root


def resource_dir() -> Path:
    """**只读**资源根：打包运行是 ``sys._MEIPASS``（onedir 下即 exe 旁的 ``_internal``），
    源码运行是仓库根。

    返回的是根而不是 ``resources/`` 目录本身：调用方自己拼 ``resources/qss``，与源码运行时
    ``Path(__file__).parents[1] / "resources"`` 的语义一致（只换根，不改拼法）。
    """
    cached = _CACHE.get("resource")
    if cached is not None:
        return cached
    if not is_frozen():
        root = _source_root()
    else:
        runtime = getattr(sys, FROZEN_RESOURCE_ATTR, None)
        # 极端情况（有人用别的工具冻结、没有 _MEIPASS）退回 exe 目录，别直接抛
        root = Path(str(runtime)) if runtime else _exe_dir()
    _CACHE["resource"] = root
    return root


def userdata_dir() -> Path:
    """**可写**运行期数据目录（``config.json`` / ``ai.json`` / ``history.json`` / 库文件）。

    目录不存在会尝试创建；建不出来也照样返回路径（写盘失败由 ``save_config`` 一类函数
    自己降级并记警告），不把界面拦在启动阶段。
    """
    cached = _CACHE.get("userdata")
    if cached is not None:
        return cached
    target = app_root() / USERDATA_DIR_NAME
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    _CACHE["userdata"] = target
    return target


def log_dir() -> Path:
    """运行日志目录（``*.jsonl``）；与 ``userdata/`` 同级，默认不创建——没人写日志就不该留空目录。"""
    cached = _CACHE.get("logs")
    if cached is not None:
        return cached
    target = app_root() / LOG_DIR_NAME
    _CACHE["logs"] = target
    return target
