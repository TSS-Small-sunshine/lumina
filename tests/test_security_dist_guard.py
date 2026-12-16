"""F1 安全回归（S-01）：构建后清理 dist/Lumina 的 userdata / logs，文档不再鼓励整包外发。

用假的 dist 目录（monkeypatch build_app.EXE）验证：
* cleanup_runtime_data 删掉 userdata / logs 与顶层 cookie 状态文件，不碰 exe / _internal；
* runtime_leftovers 能找到任意层级的 browser-profile / *-storage.json 残留，guard_dist 会拦下；
* main 在冒烟成功 / 失败 / --skip-smoke 三种情况下都会清理并复核分发目录；
* README / docs/打包.md 的新口径与 .gitignore 的凭据规则都在。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import build_app

ROOT = Path(__file__).resolve().parents[1]


def _fake_dist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "Lumina"
    root.mkdir()
    (root / "Lumina.exe").write_bytes(b"exe")
    internal = root / "_internal"
    internal.mkdir()
    (internal / "app.dll").write_bytes(b"dll")
    monkeypatch.setattr(build_app, "EXE", root / "Lumina.exe")
    return root


def _plant_runtime_data(root: Path) -> None:
    """模拟跑过 exe 的产物：真实登录态（假值）、浏览器 profile、配置与日志。"""
    userdata = root / "userdata"
    browser = userdata / "browser-profile" / "Default" / "Network"
    browser.mkdir(parents=True)
    (browser / "Cookies").write_text("fake-cookie-db", encoding="utf-8")
    (userdata / "browser-profile-storage.json").write_text(
        json.dumps({"cookies": [{"name": "JSESSIONID", "value": "fake-session"}]}),
        encoding="utf-8",
    )
    (userdata / "config.json").write_text('{"course_url": "https://example.test"}', encoding="utf-8")
    logs = root / "logs"
    logs.mkdir()
    (logs / "smoke.log").write_text("SMOKE OK", encoding="utf-8")
    (logs / "run-20261216.jsonl").write_text('{"kind": "lesson.start"}\n', encoding="utf-8")


def _patch_pipeline(monkeypatch: pytest.MonkeyPatch, root: Path, smoke) -> None:
    """让 main 跳过真实 PyInstaller 与冒烟，只测调度和清理守卫。"""
    monkeypatch.setattr(build_app, "require_pyinstaller", lambda: True)
    monkeypatch.setattr(build_app, "clean", lambda *, keep_build: None)
    monkeypatch.setattr(build_app, "build", lambda: 1.0)
    monkeypatch.setattr(build_app, "copy_notices", lambda: ["LICENSE"])
    monkeypatch.setattr(build_app, "write_build_info", lambda copied: root / "build-info.txt")
    monkeypatch.setattr(build_app, "check_assets", lambda: [])
    monkeypatch.setattr(build_app, "verify_smoke", smoke)


def test_cleanup_removes_userdata_and_logs_but_keeps_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fake_dist(tmp_path, monkeypatch)
    _plant_runtime_data(root)
    removed = build_app.cleanup_runtime_data()
    assert {"userdata", "logs"} <= set(removed)
    assert not (root / "userdata").exists()
    assert not (root / "logs").exists()
    assert (root / "Lumina.exe").read_bytes() == b"exe"
    assert (root / "_internal" / "app.dll").exists()
    assert build_app.runtime_leftovers() == []


def test_cleanup_is_idempotent_when_no_runtime_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_dist(tmp_path, monkeypatch)
    assert build_app.cleanup_runtime_data() == []
    assert build_app.runtime_leftovers() == []


def test_cleanup_removes_top_level_cookie_state_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """防御性：cookie 状态文件 / 浏览器 profile 落在 exe 顶层也一并清掉。"""
    root = _fake_dist(tmp_path, monkeypatch)
    (root / "browser-profile").mkdir()
    (root / "browser-profile-storage.json").write_text("{}", encoding="utf-8")
    removed = build_app.cleanup_runtime_data()
    assert "browser-profile" in removed
    assert "browser-profile-storage.json" in removed
    assert build_app.runtime_leftovers() == []


def test_runtime_leftovers_detects_nested_credentials_and_blocks_dist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fake_dist(tmp_path, monkeypatch)
    (root / "_internal" / "browser-profile-copy").mkdir()
    (root / "_internal" / "cookie-storage.json").write_text("{}", encoding="utf-8")
    leftovers = build_app.runtime_leftovers()
    assert any("browser-profile-copy" in item for item in leftovers)
    assert any(item.endswith("cookie-storage.json") for item in leftovers)
    assert build_app.guard_dist() is False
    assert "先别分发" in capsys.readouterr().out


def test_guard_dist_prints_prominent_distribution_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fake_dist(tmp_path, monkeypatch)
    _plant_runtime_data(root)
    assert build_app.guard_dist() is True
    out = capsys.readouterr().out
    assert "没有 userdata/、logs/" in out
    assert "绝不要把自己的账号数据发给别人" in out


def test_main_cleans_after_successful_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fake_dist(tmp_path, monkeypatch)

    def smoke() -> tuple[bool, float]:
        _plant_runtime_data(root)
        return True, 1.0

    _patch_pipeline(monkeypatch, root, smoke)
    assert build_app.main([]) == 0
    out = capsys.readouterr().out
    assert not (root / "userdata").exists()
    assert not (root / "logs").exists()
    assert "绝不要把自己的账号数据发给别人" in out


def test_main_cleans_even_when_smoke_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _fake_dist(tmp_path, monkeypatch)

    def smoke() -> tuple[bool, float]:
        _plant_runtime_data(root)
        return False, 1.0

    _patch_pipeline(monkeypatch, root, smoke)
    assert build_app.main([]) == 1
    assert not (root / "userdata").exists()
    assert not (root / "logs").exists()
    assert "绝不要把自己的账号数据发给别人" in capsys.readouterr().out


def test_main_cleans_preexisting_runtime_data_when_smoke_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _fake_dist(tmp_path, monkeypatch)
    _plant_runtime_data(root)

    def smoke() -> tuple[bool, float]:
        raise AssertionError("--skip-smoke 不应调用 verify_smoke")

    _patch_pipeline(monkeypatch, root, smoke)
    assert build_app.main(["--skip-smoke"]) == 0
    assert not (root / "userdata").exists()
    assert not (root / "logs").exists()


def test_build_info_carries_distribution_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_dist(tmp_path, monkeypatch)
    info = build_app.write_build_info([])
    assert "绝不要外发" in info.read_text(encoding="utf-8")


def test_docs_warn_about_userdata_and_logs() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    guide = (ROOT / "docs" / "打包.md").read_text(encoding="utf-8")
    for text in (readme, guide):
        assert "绝不要把自己的账号数据发给别人" in text
        assert "构建脚本已自动清理" in text
        assert "没有 `userdata/`、`logs/`" in text
    # 不再承诺 DPAPI / 密码加密；明确说明 cookie 是明文。
    assert "没有 DPAPI" in readme
    assert "明文 cookie" in readme
    assert "明文登录 cookie" in guide
    # 旧口径（鼓励整目录外发）已删除。
    assert r"整个 `dist\Lumina` 目录一起分发" not in readme
    assert r"要分发就整个 `dist\Lumina` 目录一起发" not in guide


def test_gitignore_covers_env_archives_and_secret_files() -> None:
    lines = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert {".env", ".env.*", "*.zip", "secrets.json", "*.pem", "*.key"} <= lines
    # 原有忽略规则不受影响。
    assert {"logs/", "userdata/", "dist/", "build/", ".venv/"} <= lines
