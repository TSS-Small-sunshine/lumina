"""T33 路径解析：源码运行与打包（``sys.frozen``）两种场景都要落到正确目录。

打包后的痛点全在这里：``__file__`` 指向只读的 ``_internal``，而配置 / 历史 / 日志必须
落回用户能写的地方。用例用 monkeypatch 伪造 ``sys.frozen`` / ``sys._MEIPASS`` /
``sys.executable``；只有「exe 目录不可写」那条分支改为 patch 内嵌的可写判定
（Windows 上真造一个只读目录要改 ACL，太脆，也不该由单测动系统权限）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app import paths


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    """路径结果带进程内缓存：每个用例前后各清一次，否则拿到的是上一个场景的目录。"""
    paths.reset_cache()
    yield
    paths.reset_cache()


@pytest.fixture
def repo_root() -> Path:
    """仓库根（``tests/`` 的上一级）。"""
    return Path(__file__).resolve().parents[1]


def _fake_frozen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    """伪造「打包后」：exe 在 ``tmp/exe/Lumina.exe``，资源在 ``tmp/_internal``。"""
    exe_dir = tmp_path / "exe"
    exe_dir.mkdir()
    exe = exe_dir / "Lumina.exe"
    exe.write_bytes(b"")
    internal = tmp_path / "_internal"
    internal.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return exe_dir, internal


def test_is_frozen_false_in_source_run() -> None:
    """源码运行时 ``sys.frozen`` 不存在，判定必须是 False（否则会去找 exe 目录）。"""
    assert paths.is_frozen() is False


def test_source_run_paths_follow_repo(repo_root: Path) -> None:
    """源码运行保持原有行为：资源=仓库根，userdata / logs 都在仓库下。"""
    assert paths.app_root() == repo_root
    assert paths.resource_dir() == repo_root
    assert paths.userdata_dir() == repo_root / paths.USERDATA_DIR_NAME
    assert paths.log_dir() == repo_root / paths.LOG_DIR_NAME


def test_source_run_module_constants_share_resolution(repo_root: Path) -> None:
    """各模块的默认路径常量都走 :mod:`app.paths`（源码运行时值与以前逐字相同）。"""
    from app import config, diagnostics, history
    from app.theme import qss

    userdata = repo_root / "userdata"
    assert config.CONFIG_PATH == userdata / "config.json"
    assert history.HISTORY_PATH == userdata / "history.json"
    assert diagnostics.USERDATA_DIR == userdata
    assert diagnostics.LOG_DIR == repo_root / "logs"
    assert qss.resources_dir() == repo_root / "resources"
    assert qss.qss_files("dark"), "resources/qss/dark 下应有 QSS 模板"


def test_frozen_paths_use_exe_dir_and_meipass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """打包后：资源在 ``_MEIPASS``，用户数据在 exe 同目录 ``userdata/``（并真的建出来）。"""
    exe_dir, internal = _fake_frozen(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    assert paths.is_frozen() is True
    assert paths.resource_dir() == internal
    assert paths.userdata_dir() == exe_dir / paths.USERDATA_DIR_NAME
    assert (exe_dir / paths.USERDATA_DIR_NAME).is_dir()
    assert paths.log_dir() == exe_dir / paths.LOG_DIR_NAME
    # 判可写的探测文件必须自己清掉，别在安装目录里留垃圾
    assert not list(exe_dir.glob(".lumina-write-probe-*"))


def test_frozen_readonly_exe_dir_falls_back_to_localappdata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """exe 目录不可写（装在 Program Files）时退到 ``%LOCALAPPDATA%\\Lumina\\userdata``。"""
    _fake_frozen(monkeypatch, tmp_path)
    local = tmp_path / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(paths, "_is_writable", lambda directory: False)

    assert paths.userdata_dir() == local / paths.APP_DATA_NAME / paths.USERDATA_DIR_NAME
    assert paths.log_dir() == local / paths.APP_DATA_NAME / paths.LOG_DIR_NAME


def test_frozen_without_meipass_falls_back_to_exe_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """极端情况（别的工具冻结、没有 ``_MEIPASS``）：资源根退回 exe 目录，不抛异常。"""
    exe_dir, _ = _fake_frozen(monkeypatch, tmp_path)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    assert paths.resource_dir() == exe_dir


def test_local_appdata_missing_uses_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """连 ``LOCALAPPDATA`` 都没有（被清空的环境）时退回用户目录，不崩在启动阶段。"""
    _fake_frozen(monkeypatch, tmp_path)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setattr(paths, "_is_writable", lambda directory: False)

    expected = Path.home() / "AppData" / "Local" / paths.APP_DATA_NAME / paths.USERDATA_DIR_NAME
    assert paths.userdata_dir() == expected


def test_cache_keeps_result_until_reset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """解析结果有缓存：``sys`` 变了要 ``reset_cache()`` 才重算（测试与热切换都靠它）。"""
    source = paths.userdata_dir()
    exe_dir, _ = _fake_frozen(monkeypatch, tmp_path)

    assert paths.userdata_dir() == source
    paths.reset_cache()
    assert paths.userdata_dir() == exe_dir / paths.USERDATA_DIR_NAME
