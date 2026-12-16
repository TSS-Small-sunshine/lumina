"""诊断包单测（T32）：条目齐全、密钥脱敏、缺文件不炸。

五条产品要求逐条盯住：

1. 包里必须有 ``config.json`` / ``history.json`` / ``quiz-archive.jsonl`` / 环境信息；
2. ``config.json`` 里的 ``api_key`` **明文一个都不能留**（这条是安全红线）；
3. 资料没跑过（文件缺失）时照样出包，只在 ``environment.txt`` 里记一行；
4. 配置不是合法 JSON 时整份跳过，不把原文塞进包；
5. Edge 版本探测失败写 ``unknown``。
"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from app.diagnostics import (
    APP_VERSION,
    REDACTED,
    DiagnosticsSources,
    build_diagnostics_zip,
    detect_edge_version,
    redact_json_text,
    redact_payload,
)

#: 固定生成时刻（断言 environment.txt 里的时间格式用）
NOW = datetime(2026, 12, 16, 20, 30, tzinfo=UTC)


def _write_json(path: Path, payload: object) -> None:
    """写一份 JSON 测试数据（父目录已存在）。"""
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _sources(tmp_path: Path) -> DiagnosticsSources:
    """造一套「刚跑过一轮」的数据源：配置带密钥、有历史与归档、还有一份日志。"""
    userdata = tmp_path / "userdata"
    userdata.mkdir(parents=True, exist_ok=True)
    _write_json(
        userdata / "config.json",
        {"course_url": "https://example.test/study", "rate": 1.5, "api_key": "sk-plain-secret-1234"},
    )
    _write_json(
        userdata / "ai.json",
        {
            "enabled": True,
            "base_url": "https://api.example.test/v1",
            "api_key": "sk-ai-secret-9999",
            "chat_model": "gpt-4o-mini",
        },
    )
    _write_json(userdata / "history.json", {"version": 1, "runs": []})
    (userdata / "quiz-archive.jsonl").write_text(
        json.dumps({"ts": "2026-12-16T20:00:00+08:00", "question": "1+1=?"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "run-20261216.jsonl").write_text('{"kind": "lesson.start"}\n', encoding="utf-8")
    return DiagnosticsSources(
        config_path=userdata / "config.json",
        ai_config_path=userdata / "ai.json",
        history_path=userdata / "history.json",
        quiz_archive_path=userdata / "quiz-archive.jsonl",
        log_dir=logs,
    )


def test_zip_contains_expected_entries(tmp_path: Path) -> None:
    """打包条目齐全，``environment.txt`` 排在最前（解压第一眼看到环境信息）。"""
    result = build_diagnostics_zip(tmp_path / "diag.zip", _sources(tmp_path), edge_version="143.0.3650.79", now=NOW)
    assert result.path.exists()
    assert result.entries[0] == "environment.txt"
    with zipfile.ZipFile(result.path) as archive:
        names = archive.namelist()
        assert names == list(result.entries)
        assert {
            "environment.txt",
            "config.json",
            "ai.json",
            "history.json",
            "quiz-archive.jsonl",
            "logs/run-20261216.jsonl",
        } == set(names)
        environment = archive.read("environment.txt").decode("utf-8")
    # 版本 / 系统 / Python / Edge 四样都得在（缺一个就没法定位「哪台机器哪一版」）
    assert f"应用版本：{APP_VERSION}" in environment
    assert "系统：" in environment
    assert "Python：" in environment
    assert "Edge：143.0.3650.79" in environment
    assert NOW.astimezone().strftime("%Y-%m-%d %H:%M:%S") in environment


def test_config_json_has_no_api_key(tmp_path: Path) -> None:
    """安全红线：config.json / ai.json 里的 api_key 明文不许进包。"""
    result = build_diagnostics_zip(tmp_path / "diag.zip", _sources(tmp_path), edge_version="143.0", now=NOW)
    with zipfile.ZipFile(result.path) as archive:
        config = archive.read("config.json").decode("utf-8")
        ai_config = archive.read("ai.json").decode("utf-8")
    assert "sk-plain-secret-1234" not in config
    assert "sk-ai-secret-9999" not in ai_config
    assert json.loads(config)["api_key"] == REDACTED
    assert json.loads(ai_config)["api_key"] == REDACTED
    # 非密钥字段照常保留（脱敏不是把整份配置删空）
    assert json.loads(config)["rate"] == 1.5
    assert json.loads(ai_config)["chat_model"] == "gpt-4o-mini"


def test_missing_files_still_produce_a_package(tmp_path: Path) -> None:
    """还没跑过（配置 / 历史 / 归档都不存在）时照样出包，只在附注里说明。"""
    empty = tmp_path / "nothing"
    sources = DiagnosticsSources(
        config_path=empty / "config.json",
        ai_config_path=empty / "ai.json",
        history_path=empty / "history.json",
        quiz_archive_path=empty / "quiz-archive.jsonl",
        log_dir=empty / "logs",
    )
    result = build_diagnostics_zip(tmp_path / "diag.zip", sources, edge_version="unknown", now=NOW)
    assert result.entries == ("environment.txt",)
    with zipfile.ZipFile(result.path) as archive:
        environment = archive.read("environment.txt").decode("utf-8")
    assert "不存在" in environment
    assert "运行日志：还没有日志文件，已跳过" in environment


def test_invalid_json_is_skipped_without_raw_text(tmp_path: Path) -> None:
    """配置不是合法 JSON：整份跳过，绝不把原文（可能含密钥）打进包。"""
    broken = tmp_path / "config.json"
    broken.write_text("api_key: sk-oops", encoding="utf-8")
    sources = DiagnosticsSources(config_path=broken, log_dir=None)
    result = build_diagnostics_zip(tmp_path / "diag.zip", sources, edge_version="unknown", now=NOW)
    assert "config.json" not in result.entries
    with zipfile.ZipFile(result.path) as archive:
        assert archive.namelist() == ["environment.txt"]
        environment = archive.read("environment.txt").decode("utf-8")
    assert "不是合法 JSON" in environment
    assert "sk-oops" not in environment


def test_redact_payload_hides_nested_secret_keys() -> None:
    """脱敏要递归且大小写不敏感（``apiKey`` / ``Authorization`` / 嵌套一层都挡）。"""
    payload = {
        "apiKey": "sk-a",
        "nested": {"Authorization": "Bearer b", "keep": "ok"},
        "items": [{"password": "p"}, {"keep": "v"}],
        "rate": 1.5,
    }
    redacted = redact_payload(payload)
    assert redacted["apiKey"] == REDACTED
    assert redacted["nested"]["Authorization"] == REDACTED
    assert redacted["nested"]["keep"] == "ok"
    assert redacted["items"] == [{"password": REDACTED}, {"keep": "v"}]
    assert redacted["rate"] == 1.5
    # 不改入参（诊断包不该顺手改用户的配置对象）
    assert payload["apiKey"] == "sk-a"


def test_redact_json_text_returns_none_for_broken_json() -> None:
    """不是 JSON 时返回 ``None``（调用方据此跳过整份文件）。"""
    assert redact_json_text("not json") is None
    text = redact_json_text(json.dumps({"api_key": "sk-1", "mode": "learn"}))
    assert text is not None
    assert "sk-1" not in text
    assert json.loads(text)["mode"] == "learn"


def test_edge_version_falls_back_to_unknown(tmp_path: Path, monkeypatch) -> None:
    """探测不到 Edge（目录不存在）时返回 ``unknown``，不抛错。"""
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "no-edge"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "no-edge"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-edge"))
    assert detect_edge_version() == "unknown"


def test_edge_version_reads_version_directory(tmp_path: Path, monkeypatch) -> None:
    """能读到安装目录时返回最高版本号（不启动进程、不联网）。"""
    application = tmp_path / "Microsoft" / "Edge" / "Application"
    (application / "142.0.100.1").mkdir(parents=True)
    (application / "143.0.3650.79").mkdir(parents=True)
    (application / "SetupMetrics").mkdir(parents=True)
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "other"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "other"))
    assert detect_edge_version() == "143.0.3650.79"


def test_sources_from_config_path_uses_same_directory(tmp_path: Path) -> None:
    """数据源跟着配置文件走：测试注入临时配置就不会读到真实 userdata。"""
    sources = DiagnosticsSources.from_config_path(tmp_path / "config.json")
    assert sources.config_path == tmp_path / "config.json"
    assert sources.history_path == tmp_path / "history.json"
    assert sources.quiz_archive_path == tmp_path / "quiz-archive.jsonl"
    assert sources.ai_config_path == tmp_path / "ai.json"


def test_no_temp_file_left_behind(tmp_path: Path) -> None:
    """原子写：包写完后不留 ``.tmp`` 残片。"""
    dest = tmp_path / "sub" / "diag.zip"
    build_diagnostics_zip(dest, DiagnosticsSources(log_dir=None), edge_version="unknown", now=NOW)
    assert dest.exists()
    assert list(dest.parent.glob("*.tmp")) == []

