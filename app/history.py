"""运行历史：``userdata/history.json`` 的唯一读写入口（T30）。

为什么单独一个模块：运行页要显示「最近运行」与「今日已学」，将来的学习报告 /
统计面板也要读同一份数据。让页面直接读写 JSON 会把 schema 拧进 UI；文件是干净
接口，也方便测试注入临时路径（见 :func:`resolve_history_path`）。

Schema（**v1 已冻结**，另一侧按这份读，不要再改字段名与类型）::

    {"version": 1,
     "runs": [{"course_title": str | None,
               "platform_id": str | None,
               "started_at": ISO8601,
               "finished_at": ISO8601 | None,
               "mode": "learn" | "review",
               "planned": int,
               "completed": int,
               "failed": int,
               "stop_cause": str | None,
               "duration_s": float}]}

约定：

* `runs` 按时间**正序**追加（最后一条是最新的一次），最多保留 200 条；
* 读取端永远不抛：文件缺失 / JSON 坏了 / 字段类型不对 / 单条记录不合法都只是「少一条」，
  页面照常启动（与 :mod:`app.config` 的兜底策略一致）；
* 写入端原子写（先写 `history.json.tmp` 再 `replace`），半截文件不会留在磁盘上。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

__all__ = [
    "HISTORY_PATH",
    "HISTORY_VERSION",
    "MAX_RUNS",
    "MODES",
    "RunRecord",
    "TodayStats",
    "append_run",
    "iso_now",
    "load",
    "parse_time",
    "recent",
    "resolve_history_path",
    "save",
    "today_stats",
]

LOGGER = logging.getLogger(__name__)

#: 仓库根（`app/history.py` 往上两级）：与 config.json 同住在 `userdata/` 下。
REPO_ROOT: Final = Path(__file__).resolve().parents[1]
#: 默认运行历史文件（`userdata/` 在 .gitignore 里，属于运行期数据）。
HISTORY_PATH: Final = REPO_ROOT / "userdata" / "history.json"

#: 磁盘格式版本（v1 冻结；将来加字段走 version 2，读取端再分支）。
HISTORY_VERSION: Final = 1
#: 最多保留多少条（再多就从最旧的丢：历史记的是「最近跑过什么」，不是永久档案）。
MAX_RUNS: Final = 200

#: 合法的运行模式（与 :mod:`app.config` / `core.events.RunMode` 同词汇）。
MODES: Final = ("learn", "review")


def _int(value: object) -> int:
    """任意值 → 非负整数（bool 不算数字；非法值回 0）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def _float(value: object) -> float:
    """任意值 → 非负秒数（非法值 / NaN / 无穷回 0.0）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number or number in (float("inf"), float("-inf")):
        return 0.0
    return max(number, 0.0)


def _text(value: object) -> str | None:
    """任意值 → 去空白后的字符串；空串 / 非字符串回 `None`（不拿空串冒充）。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def iso_now(moment: datetime | None = None) -> str:
    """当前时刻（或给定时刻）→ 带时区的 ISO 8601 字符串。"""
    stamp = moment if moment is not None else datetime.now().astimezone()
    if stamp.tzinfo is None:
        stamp = stamp.astimezone()
    return stamp.isoformat(timespec="seconds")


def parse_time(value: object) -> datetime | None:
    """ISO 8601 文本 → 带本机时区的 `datetime`；解析不了回 `None`。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return stamp.astimezone()


@dataclass(frozen=True, slots=True)
class RunRecord:
    """一次运行（`history.json` 的 `runs` 元素，字段与 schema 一一对应）。"""

    started_at: str
    mode: str = "learn"
    course_title: str | None = None
    platform_id: str | None = None
    finished_at: str | None = None
    planned: int = 0
    completed: int = 0
    failed: int = 0
    stop_cause: str | None = None
    duration_s: float = 0.0

    def __post_init__(self) -> None:
        """构造时就归一化：模式只认 learn/review，计数与时长夹成非负。"""
        object.__setattr__(self, "started_at", str(self.started_at).strip())
        mode = str(self.mode).strip().lower()
        object.__setattr__(self, "mode", mode if mode in MODES else "learn")
        finished = self.finished_at
        object.__setattr__(
            self, "finished_at", None if finished is None else str(finished).strip() or None
        )
        object.__setattr__(self, "planned", _int(self.planned))
        object.__setattr__(self, "completed", _int(self.completed))
        object.__setattr__(self, "failed", _int(self.failed))
        object.__setattr__(self, "duration_s", round(_float(self.duration_s), 1))
        object.__setattr__(self, "course_title", _text(self.course_title))
        object.__setattr__(self, "platform_id", _text(self.platform_id))
        object.__setattr__(self, "stop_cause", _text(self.stop_cause))

    def to_dict(self) -> dict[str, Any]:
        """落盘用的字典（键序与 schema 一致，方便人肉查看与 diff）。"""
        return {
            "course_title": self.course_title,
            "platform_id": self.platform_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "mode": self.mode,
            "planned": self.planned,
            "completed": self.completed,
            "failed": self.failed,
            "stop_cause": self.stop_cause,
            "duration_s": self.duration_s,
        }

    @classmethod
    def from_dict(cls, raw: object) -> RunRecord | None:
        """从任意 JSON 值还原一条记录；`started_at` 缺失 / 不可解析就丢掉这条。"""
        if not isinstance(raw, Mapping):
            return None
        started = _text(raw.get("started_at"))
        if started is None or parse_time(started) is None:
            return None
        return cls(
            started_at=started,
            mode=str(raw.get("mode") or "learn"),
            course_title=raw.get("course_title"),
            platform_id=raw.get("platform_id"),
            finished_at=raw.get("finished_at"),
            planned=raw.get("planned", 0),
            completed=raw.get("completed", 0),
            failed=raw.get("failed", 0),
            stop_cause=raw.get("stop_cause"),
            duration_s=raw.get("duration_s", 0.0),
        )


@dataclass(frozen=True, slots=True)
class TodayStats:
    """「今天」的汇总（运行页「今日已学」统计块的数据源）。"""

    #: 今天完成的课时数（各条 `completed` 之和）
    today_lessons: int = 0
    #: 今天累计学习秒数（各条 `duration_s` 之和）
    today_seconds: float = 0.0
    #: 今天跑过几轮
    today_runs: int = 0


def resolve_history_path(
    path: Path | str | None = None,
    *,
    config_path: Path | str | None = None,
) -> Path:
    """历史文件路径：显式传入 > 与配置文件同目录（测试注入临时目录时跟着走）> 默认位置。"""
    if path is not None:
        return path if isinstance(path, Path) else Path(str(path))
    if config_path is not None:
        return Path(str(config_path)).parent / "history.json"
    return HISTORY_PATH


def load(path: Path | str | None = None) -> list[RunRecord]:
    """读全部运行记录（按时间正序）；文件缺失 / 坏 JSON / 结构不对都回空列表。"""
    target = resolve_history_path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as err:
        LOGGER.warning("运行历史读取失败，按空历史处理（%s）：%s", target, err)
        return []
    if not isinstance(raw, Mapping):
        return []
    entries = raw.get("runs")
    if not isinstance(entries, list):
        return []
    records: list[RunRecord] = []
    for entry in entries:
        record = RunRecord.from_dict(entry)
        if record is not None:
            records.append(record)
    return records


def save(records: list[RunRecord], path: Path | str | None = None) -> bool:
    """原子写历史文件（先写 .tmp 再 replace）；失败只警告并返回 `False`。"""
    target = resolve_history_path(path)
    kept = records[-MAX_RUNS:]
    payload = json.dumps(
        {"version": HISTORY_VERSION, "runs": [record.to_dict() for record in kept]},
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f"{target.name}.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(target)
    except OSError as err:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        LOGGER.warning("运行历史写入失败（%s）：%s", target, err)
        return False
    return True


def append_run(
    run: RunRecord | Mapping[str, Any] | None,
    path: Path | str | None = None,
) -> RunRecord | None:
    """追加一条运行记录并写盘；返回归一化后的记录（记录不合法 / 写失败回 `None`）。"""
    record: RunRecord | None
    if isinstance(run, RunRecord):
        record = run
    elif isinstance(run, Mapping):
        record = RunRecord.from_dict(dict(run))
    else:
        record = None
    if record is None:
        return None
    records = load(path)
    records.append(record)
    if not save(records, path):
        return None
    return record


def recent(limit: int = 5, path: Path | str | None = None) -> list[RunRecord]:
    """最近 `limit` 条记录（**新的在前**；`limit <= 0` 回空列表）。"""
    if limit <= 0:
        return []
    return list(reversed(load(path)[-limit:]))


def today_stats(
    now: datetime | None = None,
    path: Path | str | None = None,
) -> TodayStats:
    """今天（按本机时区）的汇总：完成课时数 / 学习秒数 / 运行轮数。"""
    moment = now if now is not None else datetime.now().astimezone()
    today = moment.astimezone().date()
    lessons = 0
    seconds = 0.0
    runs = 0
    for record in load(path):
        started = parse_time(record.started_at)
        if started is None or started.date() != today:
            continue
        runs += 1
        lessons += record.completed
        seconds += record.duration_s
    return TodayStats(today_lessons=lessons, today_seconds=seconds, today_runs=runs)
