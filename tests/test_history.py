"""运行历史（:mod:`app.history`）单测：schema、原子写、坏 JSON 兜底、today_stats。

这一层是**纯数据 + 文件 IO**，不建 QApplication，跑得很快；页面侧的接线由
tests/test_ui_live.py 覆盖（run.finished → 追加一条 → 「最近运行」多一行）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.history import (
    HISTORY_VERSION,
    MAX_RUNS,
    RunRecord,
    append_run,
    iso_now,
    load,
    parse_time,
    recent,
    resolve_history_path,
    save,
    today_stats,
)

#: schema 固定字段（另一侧按这份读，少一个多一个都算破坏契约）
SCHEMA_KEYS = {
    "course_title",
    "platform_id",
    "started_at",
    "finished_at",
    "mode",
    "planned",
    "completed",
    "failed",
    "stop_cause",
    "duration_s",
}

TZ = timezone(timedelta(hours=8))


def _record(**overrides: object) -> RunRecord:
    """一条合法记录（字段都能被覆盖）。"""
    base: dict[str, object] = {
        "started_at": iso_now(),
        "mode": "learn",
        "course_title": "中国饮食文化",
        "platform_id": "wisdom",
        "finished_at": iso_now(),
        "planned": 5,
        "completed": 3,
        "failed": 1,
        "stop_cause": "completed",
        "duration_s": 180.0,
    }
    base.update(overrides)
    return RunRecord(**base)  # type: ignore[arg-type]


def test_append_writes_frozen_schema(tmp_path: Path) -> None:
    """写盘结构与 schema 完全一致（键名 / 版本 / 原子写不留 .tmp）。"""
    path = tmp_path / "history.json"
    record = _record()
    assert append_run(record, path) == record

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == HISTORY_VERSION
    assert len(raw["runs"]) == 1
    assert set(raw["runs"][0]) == SCHEMA_KEYS
    assert raw["runs"][0]["mode"] == "learn"
    assert raw["runs"][0]["duration_s"] == pytest.approx(180.0)
    assert raw["runs"][0]["course_title"] == "中国饮食文化"
    assert not path.with_name("history.json.tmp").exists()
    assert load(path) == [record]


def test_append_accepts_mapping_and_rejects_garbage(tmp_path: Path) -> None:
    """append_run 接受裸 dict（另一侧可能这么调），没 started_at 的记录直接丢。"""
    path = tmp_path / "history.json"
    record = append_run({"started_at": iso_now(), "completed": 2, "duration_s": 60}, path)
    assert record is not None and record.completed == 2

    assert append_run({"mode": "learn"}, path) is None  # 缺 started_at
    assert append_run(None, path) is None
    assert len(load(path)) == 1


def test_load_tolerates_missing_and_broken_files(tmp_path: Path) -> None:
    """文件不存在 / 坏 JSON / 结构不对都回空列表；单条坏记录只丢那一条。"""
    path = tmp_path / "history.json"
    assert load(path) == []

    path.write_text("{ 这不是 JSON", encoding="utf-8")
    assert load(path) == []

    path.write_text('{"version": 1, "runs": "nope"}', encoding="utf-8")
    assert load(path) == []

    path.write_text("[1, 2, 3]", encoding="utf-8")
    assert load(path) == []

    path.write_text(
        json.dumps(
            {
                "version": 1,
                "runs": [
                    {"started_at": "不是时间"},
                    {"started_at": iso_now(), "completed": 2},
                ],
            }
        ),
        encoding="utf-8",
    )
    records = load(path)
    assert len(records) == 1
    assert records[0].completed == 2
    assert records[0].course_title is None


def test_record_normalizes_loose_values() -> None:
    """宽松归一化：未知模式回 learn、负计数回 0、NaN 时长回 0、空串标题回 None。"""
    record = RunRecord(
        started_at=iso_now(),
        mode="WAT",
        course_title="   ",
        planned=-3,
        completed="2",
        failed=None,
        duration_s=float("nan"),
    )
    assert record.mode == "learn"
    assert record.course_title is None
    assert (record.planned, record.completed, record.failed) == (0, 2, 0)
    assert record.duration_s == 0.0


def test_recent_returns_newest_first(tmp_path: Path) -> None:
    """recent(limit) 返回最近 N 条、新的在前；limit <= 0 回空列表。"""
    path = tmp_path / "history.json"
    now = datetime.now(TZ)
    for index in range(3):
        stamp = (now - timedelta(hours=3 - index)).isoformat(timespec="seconds")
        append_run(_record(started_at=stamp, completed=index), path)

    newest = recent(2, path)
    assert [record.completed for record in newest] == [2, 1]
    assert len(recent(10, path)) == 3
    assert recent(0, path) == []


def test_today_stats_counts_only_today(tmp_path: Path) -> None:
    """today_stats 只算今天（本机时区）的轮次：轮数 / 完成课时 / 学习秒数。"""
    path = tmp_path / "history.json"
    now = datetime.now(TZ)
    # 用「当天 00:01」而不是 now-30min：凌晨 0 点后 30 分钟内 now-30min 会落到昨天，
    # 这个用例就会在每天零点后随机失败（时间相关的 flaky）。
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_stamp = (day_start + timedelta(minutes=1)).isoformat(timespec="seconds")
    yesterday_stamp = (now - timedelta(days=1, hours=2)).isoformat(timespec="seconds")

    append_run(_record(started_at=today_stamp, completed=3, duration_s=125.5), path)
    append_run(_record(started_at=today_stamp, completed=1, duration_s=60.0), path)
    append_run(_record(started_at=yesterday_stamp, completed=9, duration_s=999.0), path)

    stats = today_stats(now, path)
    assert stats.today_runs == 2
    assert stats.today_lessons == 4
    assert stats.today_seconds == pytest.approx(185.5)

    # 时间挪到明天再看：今天的两轮都不算
    tomorrow = now + timedelta(days=1)
    assert today_stats(tomorrow, path).today_runs == 0


def test_history_caps_at_max_runs(tmp_path: Path) -> None:
    """写盘最多留 MAX_RUNS 条，且丢的是最旧的（新的留在末尾）。"""
    path = tmp_path / "history.json"
    records = [_record(completed=index) for index in range(MAX_RUNS + 5)]
    assert save(records, path) is True

    kept = load(path)
    assert len(kept) == MAX_RUNS
    assert kept[0].completed == 5  # 前 5 条被丢掉
    assert kept[-1].completed == MAX_RUNS + 4


def test_resolve_history_path_follows_config_path(tmp_path: Path) -> None:
    """测试注入临时配置目录时，历史跟着走同一目录（不会污染真实 userdata）。"""
    config = tmp_path / "userdata" / "config.json"
    assert resolve_history_path(None, config_path=config) == config.parent / "history.json"
    explicit = tmp_path / "custom" / "runs.json"
    assert resolve_history_path(explicit, config_path=config) == explicit
    assert resolve_history_path(None).name == "history.json"


def test_parse_time_handles_naive_and_bad_values() -> None:
    """parse_time：带时区 / 不带时区都能读，坏值回 None。"""
    assert parse_time("2026-12-16T10:00:00+08:00") is not None
    assert parse_time("2026-12-16T10:00:00") is not None
    assert parse_time("2026-12-16") is not None
    assert parse_time("nope") is None
    assert parse_time(None) is None
