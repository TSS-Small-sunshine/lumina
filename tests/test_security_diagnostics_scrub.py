"""F1 安全回归（S-03）：诊断包字符串内嵌凭据脱敏。

审计确认旧实现只按 dict key 脱敏，字符串里的 Bearer / api_key=... / URL user:pass@ /
query token 原样进包，logs/*.jsonl 与 quiz-archive.jsonl 更是原文打包。
这里覆盖：
* scrub_text 对各类内嵌凭据打码，正常中文 / 普通 URL / 普通 query 参数不变，且幂等；
* redact_payload 递归：密钥键照旧打码，其余字符串值也会 scrub；
* build_diagnostics_zip：config / ai / history / quiz-archive / logs / environment 全链路无明文泄露。
"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.diagnostics import (
    REDACTED,
    DiagnosticsSources,
    build_diagnostics_zip,
    redact_json_text,
    redact_payload,
    scrub_jsonl_text,
    scrub_text,
)

NOW = datetime(2026, 12, 16, 20, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("raw", "secrets"),
    [
        ("Authorization: Bearer sk-EMBEDDED-1234567890", ("sk-EMBEDDED-1234567890",)),
        ("Bearer abcdef123456", ("abcdef123456",)),
        ("api_key=sk-INJSONSTRING-1234&x=1", ("sk-INJSONSTRING-1234",)),
        ("token=TOPSECRET123 password=hunter2", ("TOPSECRET123", "hunter2")),
        ("https://user:pass@api.example.test/v1?key=QUERYTOKEN", ("user:pass", "QUERYTOKEN")),
        (
            "https://api.example.test/v1?access_token=AAA&token=BBB&secret=CCC&foo=bar",
            ("AAA", "BBB", "CCC"),
        ),
        ("Cookie: SESSION=RAWCOOKIEVALUE", ("RAWCOOKIEVALUE",)),
        ("password: 'quoted-secret'", ("quoted-secret",)),
        (json.dumps({"api_key": "sk-JSON-1234567"}), ("sk-JSON-1234567",)),
    ],
)
def test_scrub_text_masks_embedded_credentials(raw: str, secrets: tuple[str, ...]) -> None:
    """Bearer / api_key / token / password / URL userinfo / query token 全部打码，且幂等。"""
    cleaned = scrub_text(raw)
    for secret in secrets:
        assert secret not in cleaned
    assert REDACTED in cleaned
    assert scrub_text(cleaned) == cleaned


@pytest.mark.parametrize(
    "raw",
    [
        "数列极限唯一吗？1+1=2",
        "https://example.test/course/1?page=2&size=20",
        "普通课程名 · 第 1 章",
        "",
    ],
)
def test_scrub_text_keeps_normal_text_unchanged(raw: str) -> None:
    """正常中文 / 普通 URL / 普通 query 参数原样保留。"""
    assert scrub_text(raw) == raw


def test_scrub_text_url_keeps_host_and_non_sensitive_params() -> None:
    cleaned = scrub_text("https://api.example.test/v1?key=QUERYTOKEN&model=gpt-4o-mini")
    assert "api.example.test/v1" in cleaned
    assert "model=gpt-4o-mini" in cleaned
    assert "QUERYTOKEN" not in cleaned
    assert "key=***" in cleaned


def test_scrub_text_handles_authorization_and_cookie_headers() -> None:
    text = "Authorization: Bearer sk-EMBEDDED-1234567890\nCookie: SESSION=RAWCOOKIEVALUE; OTHER=x"
    cleaned = scrub_text(text)
    assert "sk-EMBEDDED" not in cleaned
    assert "RAWCOOKIEVALUE" not in cleaned
    assert "Authorization: ***" in cleaned
    assert "Cookie: ***" in cleaned


def test_scrub_text_masks_query_key_even_without_url_scheme() -> None:
    """query / fragment 风格参数即使出现在裸文本里也要打码；普通参数不动。"""
    cleaned = scrub_text("/api/refresh?key=RAWKEY123&access_token=RAWACCESS&page=2#secret=RAWSECRET")
    assert "RAWKEY123" not in cleaned
    assert "RAWACCESS" not in cleaned
    assert "RAWSECRET" not in cleaned
    assert "page=2" in cleaned


def test_redact_payload_scrubs_strings_and_nested_values() -> None:
    """按 key 脱敏保持原行为；非密钥 key 的字符串值里内嵌的凭据也要打码。"""
    payload = {
        "api_key": "sk-plain-secret-1234",
        "base_url": "https://user:pass@api.example.test/v1?key=QUERYTOKEN",
        "note": "Authorization: Bearer sk-EMBEDDED-1234567890",
        "nested": {"headers": "Cookie: SESSION=RAWCOOKIEVALUE", "keep": "ok"},
        "items": ["api_key=sk-LIST-1234567890", {"password": "p"}, {"keep": "v"}],
        "rate": 1.5,
    }
    redacted = redact_payload(payload)
    dumped = json.dumps(redacted, ensure_ascii=False)
    for secret in (
        "sk-plain-secret-1234",
        "user:pass",
        "QUERYTOKEN",
        "sk-EMBEDDED",
        "RAWCOOKIEVALUE",
        "sk-LIST-1234567890",
    ):
        assert secret not in dumped
    assert redacted["api_key"] == REDACTED
    assert redacted["nested"]["keep"] == "ok"
    assert redacted["items"][2] == {"keep": "v"}
    assert redacted["rate"] == 1.5
    assert "api.example.test/v1" in redacted["base_url"]
    # 不改入参：诊断包不该顺手改用户的配置对象。
    assert payload["note"] == "Authorization: Bearer sk-EMBEDDED-1234567890"


def test_redact_json_text_scrubs_embedded_secrets_in_string_values() -> None:
    raw = json.dumps(
        {
            "note": "api_key=sk-INJSONSTRING-1234",
            "base_url": "https://u:p@h.test/v1?token=T",
            "mode": "learn",
        }
    )
    text = redact_json_text(raw)
    assert text is not None
    assert "sk-INJSONSTRING-1234" not in text
    assert "u:p@" not in text
    assert "token=T" not in text
    data = json.loads(text)
    assert data["mode"] == "learn"
    assert data["base_url"] == "https://***@h.test/v1?token=***"


def test_scrub_jsonl_text_scrubs_every_line_and_keeps_line_count() -> None:
    text = '{"token":"T1"}\nplain token=T2\n\n'
    out = scrub_jsonl_text(text)
    assert "T1" not in out
    assert "T2" not in out
    assert out.count("\n") == text.count("\n")
    assert out.endswith("\n\n")


def _sources(tmp_path: Path) -> DiagnosticsSources:
    """造一套带内嵌凭据的 userdata / logs（日志与归档刻意混入非法 JSON 行）。"""
    userdata = tmp_path / "userdata"
    userdata.mkdir(parents=True, exist_ok=True)
    (userdata / "config.json").write_text(
        json.dumps(
            {
                "api_key": "sk-plain-secret-1234",
                "note": "api_key=sk-INJSONSTRING-1234",
                "rate": 1.5,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (userdata / "ai.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "base_url": "https://user:pass@api.example.test/v1?key=QUERYTOKEN",
                "api_key": "sk-ai-secret-9999",
                "chat_model": "gpt-4o-mini",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (userdata / "history.json").write_text(
        json.dumps(
            {"version": 1, "runs": [{"url": "https://h.test/x?access_token=HISTTOKEN"}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    archive_lines = [
        json.dumps({"question": "普通题目：1+1=?", "answer": "2"}, ensure_ascii=False),
        json.dumps(
            {"question": "题目里带 Bearer sk-QUIZ-1234567", "feedback": "=WEBSERVICE(...)"},
            ensure_ascii=False,
        ),
        "坏行不用 JSON token=RAWARCHIVETOKEN",
    ]
    (userdata / "quiz-archive.jsonl").write_text(
        "\n".join(archive_lines) + "\n", encoding="utf-8"
    )
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_lines = [
        json.dumps({"msg": "Authorization: Bearer sk-INLOG-123456"}, ensure_ascii=False),
        json.dumps({"msg": "api_key=sk-LOGKEY-1234 token=LOGTOKEN"}, ensure_ascii=False),
        "纯文本 url=https://user:pass@log.test/x?secret=LOGSECRET",
    ]
    (logs / "run-20261216.jsonl").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    return DiagnosticsSources(
        config_path=userdata / "config.json",
        ai_config_path=userdata / "ai.json",
        history_path=userdata / "history.json",
        quiz_archive_path=userdata / "quiz-archive.jsonl",
        log_dir=logs,
    )


def test_zip_scrubs_config_archive_logs_and_environment(tmp_path: Path) -> None:
    """全链路：zip 里的所有条目都不含任何明文凭据；正常内容仍然保留。"""
    result = build_diagnostics_zip(
        tmp_path / "diag.zip", _sources(tmp_path), edge_version="143.0", now=NOW
    )
    with zipfile.ZipFile(result.path) as archive:
        names = archive.namelist()
        texts = {name: archive.read(name).decode("utf-8") for name in names}
    assert names[0] == "environment.txt"
    assert "quiz-archive.jsonl" in names
    assert "logs/run-20261216.jsonl" in names
    all_text = "\n".join(texts.values())
    for secret in (
        "sk-plain-secret-1234",
        "sk-INJSONSTRING-1234",
        "user:pass",
        "QUERYTOKEN",
        "sk-ai-secret-9999",
        "HISTTOKEN",
        "sk-QUIZ-1234567",
        "RAWARCHIVETOKEN",
        "sk-INLOG-123456",
        "sk-LOGKEY-1234",
        "LOGTOKEN",
        "LOGSECRET",
    ):
        assert secret not in all_text, f"诊断包里出现明文凭据：{secret}"

    # 非凭据内容保留：题目正文、模型名、rate 等仍可供排查。
    assert "普通题目：1+1=?" in texts["quiz-archive.jsonl"]
    assert json.loads(texts["ai.json"])["chat_model"] == "gpt-4o-mini"
    assert json.loads(texts["config.json"])["rate"] == 1.5
    assert "api.example.test/v1" in texts["ai.json"]

    # 日志与归档逐行脱敏但行数不变；合法 JSON 行仍可解析。
    archive_lines = texts["quiz-archive.jsonl"].splitlines()
    log_lines = texts["logs/run-20261216.jsonl"].splitlines()
    assert len(archive_lines) == 3
    assert len(log_lines) == 3
    assert json.loads(archive_lines[0])["question"] == "普通题目：1+1=?"
    assert json.loads(log_lines[0])["msg"].startswith("Authorization:")
    assert "已逐行脱敏" in texts["environment.txt"]


def test_zip_environment_text_is_also_scrubbed(tmp_path: Path, monkeypatch) -> None:
    """environment.txt 里的工作目录等自由文本同样过 scrub_text。"""
    monkeypatch.setattr("app.diagnostics.os.getcwd", lambda: "C:/work?token=ENVTOKEN")
    result = build_diagnostics_zip(
        tmp_path / "diag.zip", DiagnosticsSources(log_dir=None), edge_version="unknown", now=NOW
    )
    with zipfile.ZipFile(result.path) as archive:
        environment = archive.read("environment.txt").decode("utf-8")
    assert "ENVTOKEN" not in environment
    assert "token=***" in environment
