"""学习报告内核（T31）：运行历史 + 弹题归档 → 可读报告（纯函数，无 Qt / 无浏览器 / 无网络）。

为什么单开一个模块：报告回答的是「跑完之后看什么」，属于数据层，界面只负责画。它和
:mod:`core.events` 的分工是「事件流 → 归档文件」：运行期由 Runner 发事件，收尾时把一轮
运行的结论写进 ``userdata/history.json``、把每次弹题追加进 ``userdata/quiz-archive.jsonl``；
本模块只读这两份文件（或直接吃模型列表），所以单测不碰浏览器、不需要真机。

数据契约（**冻结**，改字段等于改文件格式）：

``userdata/history.json``::

    {"version": 1,
     "runs": [{"course_title": str|null, "platform_id": str|null,
               "started_at": "2026-12-16T12:00:00+08:00", "finished_at": str|null,
               "mode": "learn"|"review", "planned": 10, "completed": 8, "failed": 1,
               "stop_cause": str|null, "duration_s": 3600.0}]}

``userdata/quiz-archive.jsonl``（一行一条）::

    {"ts": str, "course_title": str|null, "lesson_title": str|null,
     "kind": "judge"|"single"|"multiple"|"unknown", "question": str, "options": [str],
     "chosen": [int], "correct_answer": str|null, "feedback": str|null,
     "status": "answered"|"answered_with_close"|"failed"|"need_human"}

容错原则（这两份文件用户会手改，坏数据不能把界面拦在启动阶段）：

* 文件不存在 → 空结果、不抛异常；文件读不出来 / 不是 JSON → 空结果 + 一条 warning；
* 单条记录坏了（JSONL 不是 JSON / 不是对象 / 字段类型彻底不对）→ 跳过并计数；
* 单个字段缺失 → 用默认值；枚举里没见过的取值 → 收成兜底值（题型 ``unknown``、状态
  ``failed``）：归档是**历史**数据，将来加状态不能让旧报告整条丢掉。

正确率口径（需求「无法判定时不计入分母」）：只有「已作答（answered / answered_with_close）」
且「正确答案能落到选项上」且「我的答案能落到选项上」的题才进分母；「转人工」「作答失败」
「平台没给正确答案」都算无法判定 —— 拿它们当错题算会把正确率压低成假数据。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from core.events import RunMode

__all__ = [
    "HISTORY_VERSION",
    "NO_DATA_NOTE",
    "UNNAMED_COURSE",
    "CourseReport",
    "HistoryLoad",
    "QuizArchiveLoad",
    "QuizArchiveStatus",
    "QuizKind",
    "QuizRecord",
    "QuizVerdict",
    "ReportTotals",
    "RunRecord",
    "StudyReport",
    "TimelineDay",
    "build_report",
    "judge_answer",
    "load_history",
    "load_quiz_archive",
    "render_markdown",
]

LOGGER = logging.getLogger(__name__)

#: ``history.json`` 的契约版本（加字段不升版本，删/改语义才升）。
HISTORY_VERSION: Final = 1
#: 没有课程名时的展示文案（``None`` 与空串合并成同一门课）。
UNNAMED_COURSE: Final = "（未命名课程）"
#: 空数据的明确文案（报告页 / 导出文件都直接显示这句，不留一张空表）。
NO_DATA_NOTE: Final = "还没有学习记录：跑一轮课程后，这里会显示完成课时、学习时长和弹题正确率。"

#: 判断题「真」的文案集合（平台反馈给的是「对 / 正确 / √」，选项文案可能是另一种）。
_TRUE_WORDS: Final = frozenset({"对", "正确", "是", "√", "✓", "t", "true", "yes", "y"})
#: 判断题「假」的文案集合。
_FALSE_WORDS: Final = frozenset({"错", "错误", "否", "×", "✗", "x", "f", "false", "no", "n"})
#: 选项正文前的序号前缀（``C. 答案`` / ``C、答案`` / ``C）答案``）。
_LABEL_PREFIX: Final = re.compile(r"^[A-Za-z]\s*[.、:：)）]\s*")
#: 正确答案里可以忽略的分隔符（多选会写成 ``A,B`` / ``A、B`` / ``AB``）。
_ANSWER_SEPARATORS: Final = re.compile(r"[\s,，、;；/]+")


class QuizKind(StrEnum):
    """归档题型（取值与 :class:`core.playback.quiz.QuizKind` 一致，报告层不依赖播放层）。"""

    JUDGE = "judge"
    SINGLE = "single"
    MULTIPLE = "multiple"
    #: 认不出结构（平台改版 / 解析失败）：只计入总数，不猜对错。
    UNKNOWN = "unknown"


class QuizArchiveStatus(StrEnum):
    """归档口径的作答结论（**四态**，比 :class:`core.playback.quiz.QuizStatus` 粗）。

    运行期有 13 个细分状态（``click_blocked`` / ``submit_failed`` / ``stale`` …），归档时
    统一收敛成四态：作答成功两条 + 作答失败 + 转人工。所以这里不是重复定义 —— 报告不需要
    知道「点是没点出去」，只需要知道「这题到底答没答、算不算数」。
    """

    ANSWERED = "answered"
    ANSWERED_WITH_CLOSE = "answered_with_close"
    FAILED = "failed"
    NEED_HUMAN = "need_human"


class QuizVerdict(StrEnum):
    """一条弹题的判定结果（``UNKNOWN`` = 无法判定，**不进正确率分母**）。"""

    CORRECT = "correct"
    WRONG = "wrong"
    UNKNOWN = "unknown"


class RunRecord(BaseModel):
    """一轮运行的历史记录（``history.json`` 里 ``runs`` 的元素）。

    容错：字段全有默认值，缺字段也能读；``extra="ignore"`` 让将来加字段不炸旧代码。
    ``started_at`` 缺失时这条记录仍计入完成课时 / 时长，但**不进时间线**（没日期就没法
    按天汇总，不猜）。
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    course_title: str | None = None
    platform_id: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    mode: RunMode = RunMode.LEARN
    planned: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    stop_cause: str | None = None
    duration_s: float = Field(default=0.0, ge=0.0)

    @field_validator("mode", mode="before")
    @classmethod
    def _tolerant_mode(cls, value: object) -> object:
        """模式只认 ``learn`` / ``review``，其它（旧版本 / 手改坏了）按学习模式收下。"""
        if isinstance(value, RunMode):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in {mode.value for mode in RunMode}:
                return text
        return RunMode.LEARN

    @property
    def effective_duration_s(self) -> float:
        """本轮耗时：优先用记录的 ``duration_s``，缺失时用起止时间推算（都没有就是 0）。"""
        if self.duration_s > 0:
            return self.duration_s
        if self.started_at is not None and self.finished_at is not None:
            return max((self.finished_at - self.started_at).total_seconds(), 0.0)
        return 0.0


class QuizRecord(BaseModel):
    """一条弹题归档（``quiz-archive.jsonl`` 的一行）。

    ``chosen`` 是**选项下标（0 起）**，与 ``options`` 对齐（与运行期
    :attr:`core.playback.quiz.QuizResult.selected` 的口径一致）。
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    ts: datetime | None = None
    course_title: str | None = None
    lesson_title: str | None = None
    kind: QuizKind = QuizKind.UNKNOWN
    question: str = ""
    options: tuple[str, ...] = ()
    chosen: tuple[int, ...] = ()
    correct_answer: str | None = None
    feedback: str | None = None
    status: QuizArchiveStatus = QuizArchiveStatus.FAILED

    @field_validator("kind", mode="before")
    @classmethod
    def _tolerant_kind(cls, value: object) -> object:
        """没见过的题型收成 ``unknown``（历史数据不该因为新题型整条丢掉）。"""
        if isinstance(value, QuizKind):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in {kind.value for kind in QuizKind}:
                return text
        return QuizKind.UNKNOWN

    @field_validator("status", mode="before")
    @classmethod
    def _tolerant_status(cls, value: object) -> object:
        """没见过的状态收成 ``failed``：运行期细分状态最终都落回「没答上 / 转人工」。"""
        if isinstance(value, QuizArchiveStatus):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in {status.value for status in QuizArchiveStatus}:
                return text
        return QuizArchiveStatus.FAILED


@dataclass(frozen=True, slots=True)
class HistoryLoad:
    """``load_history`` 的结果：有效的 runs + 跳过的坏行 + 可展示的提示。

    Attributes:
        runs: 解析成功的运行记录（保持文件里的顺序）。
        warnings: 人话提示（文件读不出来 / 哪一条坏行被跳过）；报告页可直接展示。
        skipped: 坏行（类型不对、字段非法）的条数。
        version: 文件里声明的契约版本（缺省按 :data:`HISTORY_VERSION`）。
    """

    runs: tuple[RunRecord, ...] = ()
    warnings: tuple[str, ...] = ()
    skipped: int = 0
    version: int = HISTORY_VERSION


@dataclass(frozen=True, slots=True)
class QuizArchiveLoad:
    """``load_quiz_archive`` 的结果：有效的弹题记录 + 跳过的坏行 + 可展示的提示。"""

    records: tuple[QuizRecord, ...] = ()
    warnings: tuple[str, ...] = ()
    skipped: int = 0


class TimelineDay(BaseModel):
    """时间线的「一天」：按 ``started_at`` 所在日期汇总（跨天运行记在开始那天）。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    day: date
    lessons_done: int = 0
    lessons_failed: int = 0
    seconds: float = 0.0


class CourseReport(BaseModel):
    """单门课的聚合结果（``course_title`` 为 ``None`` 的课合并成一门「未命名课程」）。

    ``quiz_total`` 是**归档里的题数**，``quiz_graded`` 才是正确率分母（可判定的题数）。
    两者分开是为了让界面能说清「4 题里只有 2 题判得了对错」。
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    course_title: str
    lessons_done: int = 0
    lessons_failed: int = 0
    total_seconds: float = 0.0
    runs: tuple[RunRecord, ...] = ()
    quiz_total: int = 0
    quiz_correct: int = 0
    quiz_graded: int = 0
    quiz_accuracy: float | None = None
    timeline: tuple[TimelineDay, ...] = ()


class ReportTotals(BaseModel):
    """全书汇总（口径与 :class:`CourseReport` 一致，正确率按**总分母**重算）。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    course_count: int = 0
    run_count: int = 0
    day_count: int = 0
    lessons_done: int = 0
    lessons_failed: int = 0
    total_seconds: float = 0.0
    quiz_total: int = 0
    quiz_correct: int = 0
    quiz_graded: int = 0
    quiz_accuracy: float | None = None


class StudyReport(BaseModel):
    """一份完整的学习报告（界面 / Markdown / CSV 的唯一数据源）。

    ``courses`` 按课程名排序（同名合并），保证同一份数据每次渲染出的表格顺序一致。
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    generated_at: datetime
    courses: tuple[CourseReport, ...] = ()
    totals: ReportTotals = Field(default_factory=ReportTotals)


# ---------------------------------------------------------------------------
# 纯函数层 1：答案判定（报告与导出共用同一份口径，避免两处各算一套）
# ---------------------------------------------------------------------------


def _norm_text(text: str) -> str:
    """归一化文案：压空白、去首尾标点、小写（比对答案用，不改原值）。"""
    collapsed = " ".join(str(text).split())
    return collapsed.strip(" .,;:、。；：!?！？()（）[]【】\"'“”‘’").lower()


def _truth_word(text: str) -> str | None:
    """判断题文案 → ``"true"`` / ``"false"`` / ``None``（对 / 正确 / √ 都算真）。"""
    norm = _norm_text(text)
    if norm in _TRUE_WORDS:
        return "true"
    if norm in _FALSE_WORDS:
        return "false"
    return None


def _match_option(options: Sequence[str], answer: str) -> frozenset[int] | None:
    """按**文案**把答案落到选项下标（``C. 丙`` 这类带序号前缀的也认）。

    依次尝试：整串相等 → 去掉序号前缀后相等 → 判断题同义词（对/正确、错/错误）。
    落不下来返回 ``None``（调用方按「无法判定」处理，不猜）。
    """
    norm_answer = _norm_text(answer)
    if not norm_answer:
        return None
    stripped = _norm_text(_LABEL_PREFIX.sub("", norm_answer))
    for target in (norm_answer, stripped):
        if not target:
            continue
        hits = frozenset(index for index, text in enumerate(options) if _norm_text(text) == target)
        if hits:
            return hits
    truth = _truth_word(norm_answer) or _truth_word(stripped)
    if truth is not None:
        hits = frozenset(index for index, text in enumerate(options) if _truth_word(text) == truth)
        if hits:
            return hits
    return None


def _answer_indices(record: QuizRecord) -> frozenset[int] | None:
    """``correct_answer`` → 选项下标集合；落不下来返回 ``None``。

    平台反馈的正确答案有两种形态：选项首字母（``C`` / ``AB``）或选项原文（``对`` /
    ``正确``）。字母形态优先按 A=0 映射（多选直接拆成集合），字母越界（选项只有 2 个
    却给了 ``E``）就退回文案匹配 —— 宁可不判定，也不要按错行算。
    """
    options = record.options
    raw = (record.correct_answer or "").strip()
    if not options or not raw:
        return None
    compact = _ANSWER_SEPARATORS.sub("", raw)
    if compact and compact.isascii() and compact.isalpha():
        indices = frozenset(ord(char.upper()) - ord("A") for char in compact)
        if all(0 <= index < len(options) for index in indices):
            return indices
    return _match_option(options, raw)


def _chosen_indices(record: QuizRecord) -> frozenset[int] | None:
    """``chosen`` → 合法选项下标集合；空 / 全越界返回 ``None``。"""
    count = len(record.options)
    picked = frozenset(index for index in record.chosen if 0 <= index < count)
    return picked or None


def judge_answer(record: QuizRecord) -> QuizVerdict:
    """判定一条弹题是否答对（报告聚合与导出「是否答对」列共用这一处口径）。

    只有「已作答」的题才判：转人工 / 作答失败一律 ``UNKNOWN``（没提交出去，对错无从谈起）。
    """
    if record.status not in (QuizArchiveStatus.ANSWERED, QuizArchiveStatus.ANSWERED_WITH_CLOSE):
        return QuizVerdict.UNKNOWN
    correct = _answer_indices(record)
    chosen = _chosen_indices(record)
    if correct is None or chosen is None:
        return QuizVerdict.UNKNOWN
    return QuizVerdict.CORRECT if correct == chosen else QuizVerdict.WRONG


# ---------------------------------------------------------------------------
# 纯函数层 2：读归档（坏行跳过并计数，绝不把异常抛给界面）
# ---------------------------------------------------------------------------


def _brief(err: ValidationError) -> str:
    """异常压成一句人话（只取第一条：坏行提示不必刷屏）。"""
    errors = err.errors()
    if not errors:
        return str(err)
    first = errors[0]
    loc = ".".join(str(part) for part in first.get("loc", ()))
    message = str(first.get("msg", "")).strip()
    return f"{loc}: {message}".strip(": ") if loc else message


def load_history(path: Path | str) -> HistoryLoad:
    """读 ``userdata/history.json``；文件缺失 / 损坏都回空历史，**从不抛异常**。

    接受 ``{"version": 1, "runs": [...]}`` 契约形态，也容忍裸数组（手写的测试数据常见）。
    单条 run 解析失败时跳过并计数，其余照常可用 —— 一条坏记录不该让整份报告变空。
    """
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return HistoryLoad()
    except (OSError, ValueError) as err:
        LOGGER.warning("运行历史读取失败（%s）：%s", target, err)
        return HistoryLoad(warnings=(f"运行历史读取失败（{target.name}）：{err}",))
    try:
        payload: Any = json.loads(raw)
    except ValueError as err:
        LOGGER.warning("运行历史不是合法 JSON（%s）：%s", target, err)
        return HistoryLoad(warnings=(f"运行历史不是合法 JSON（{target.name}）：{err}",))

    version = HISTORY_VERSION
    if isinstance(payload, dict):
        raw_version = payload.get("version")
        if isinstance(raw_version, int) and not isinstance(raw_version, bool):
            version = raw_version
        runs_raw = payload.get("runs")
    elif isinstance(payload, list):
        runs_raw = payload
    else:
        return HistoryLoad(
            version=version,
            warnings=(f"运行历史结构不认识（{target.name}）：期望对象或数组",),
        )
    if not isinstance(runs_raw, list):
        return HistoryLoad(version=version, warnings=(f"运行历史缺少 runs 数组（{target.name}）",))

    runs: list[RunRecord] = []
    warnings: list[str] = []
    skipped = 0
    for index, item in enumerate(runs_raw):
        try:
            runs.append(RunRecord.model_validate(item))
        except ValidationError as err:
            skipped += 1
            warnings.append(f"runs[{index}] 已跳过：{_brief(err)}")
    if skipped:
        LOGGER.debug("运行历史跳过 %d 条坏记录（%s）", skipped, target)
    return HistoryLoad(runs=tuple(runs), warnings=tuple(warnings), skipped=skipped, version=version)


def load_quiz_archive(path: Path | str) -> QuizArchiveLoad:
    """读 ``userdata/quiz-archive.jsonl``（一行一条）；文件缺失回空，坏行跳过并计数。

    空行（含文件末尾的换行）直接忽略 —— 那是正常的，不算坏行也不报警。
    """
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return QuizArchiveLoad()
    except (OSError, ValueError) as err:
        LOGGER.warning("弹题归档读取失败（%s）：%s", target, err)
        return QuizArchiveLoad(warnings=(f"弹题归档读取失败（{target.name}）：{err}",))

    records: list[QuizRecord] = []
    warnings: list[str] = []
    skipped = 0
    for line_no, line in enumerate(raw.splitlines(), start=1):
        text = line.strip().lstrip("\ufeff")
        if not text:
            continue
        try:
            payload: Any = json.loads(text)
        except ValueError:
            skipped += 1
            warnings.append(f"quiz-archive 第 {line_no} 行不是 JSON，已跳过")
            continue
        if not isinstance(payload, dict):
            skipped += 1
            warnings.append(f"quiz-archive 第 {line_no} 行不是对象，已跳过")
            continue
        try:
            records.append(QuizRecord.model_validate(payload))
        except ValidationError as err:
            skipped += 1
            warnings.append(f"quiz-archive 第 {line_no} 行字段非法，已跳过：{_brief(err)}")
    if skipped:
        LOGGER.debug("弹题归档跳过 %d 行坏数据（%s）", skipped, target)
    return QuizArchiveLoad(records=tuple(records), warnings=tuple(warnings), skipped=skipped)


# ---------------------------------------------------------------------------
# 纯函数层 3：聚合
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Bucket:
    """聚合一门课的中间容器（可变，构建完就丢掉，不进公开模型）。"""

    runs: list[RunRecord] = field(default_factory=list)
    quizzes: list[QuizRecord] = field(default_factory=list)


def _course_key(title: str | None) -> str:
    """课程分组键：``None`` 与空串合并成同一门课（不拿空串当另一门课）。"""
    return (title or "").strip()


def _run_sort_key(run: RunRecord) -> tuple[bool, float]:
    """按开始时间排序的键：没有开始时间的排最后，且不因 naive/aware 混用而炸。"""
    if run.started_at is None:
        return (True, 0.0)
    return (False, run.started_at.timestamp())


def _build_timeline(runs: Sequence[RunRecord]) -> tuple[TimelineDay, ...]:
    """把一门课的 runs 按天汇总（跨天运行记在**开始那天**，不拆分）。"""
    days: dict[date, list[float]] = {}
    for run in runs:
        if run.started_at is None:
            continue
        acc = days.setdefault(run.started_at.date(), [0.0, 0.0, 0.0])
        acc[0] += run.completed
        acc[1] += run.failed
        acc[2] += run.effective_duration_s
    return tuple(
        TimelineDay(
            day=day,
            lessons_done=int(values[0]),
            lessons_failed=int(values[1]),
            seconds=values[2],
        )
        for day, values in sorted(days.items())
    )


def _accuracy(correct: int, graded: int) -> float | None:
    """正确率：分母为 0 时是 ``None``（「没有可判定的题」≠「正确率 0%」）。"""
    return correct / graded if graded else None


def _course_report(key: str, bucket: _Bucket) -> CourseReport:
    """把一门课的 runs / quizzes 压成 :class:`CourseReport`。"""
    runs = tuple(sorted(bucket.runs, key=_run_sort_key))
    correct = 0
    graded = 0
    for record in bucket.quizzes:
        verdict = judge_answer(record)
        if verdict is QuizVerdict.UNKNOWN:
            continue
        graded += 1
        if verdict is QuizVerdict.CORRECT:
            correct += 1
    return CourseReport(
        course_title=key or UNNAMED_COURSE,
        lessons_done=sum(run.completed for run in runs),
        lessons_failed=sum(run.failed for run in runs),
        total_seconds=sum(run.effective_duration_s for run in runs),
        runs=runs,
        quiz_total=len(bucket.quizzes),
        quiz_correct=correct,
        quiz_graded=graded,
        quiz_accuracy=_accuracy(correct, graded),
        timeline=_build_timeline(runs),
    )


def _as_runs(history: HistoryLoad | Sequence[RunRecord]) -> tuple[RunRecord, ...]:
    """``build_report`` 的入参归一化：既吃加载结果，也吃裸列表（测试更顺手）。"""
    if isinstance(history, HistoryLoad):
        return history.runs
    return tuple(history)


def _as_quizzes(quizzes: QuizArchiveLoad | Sequence[QuizRecord]) -> tuple[QuizRecord, ...]:
    """同上：弹题侧接受 :class:`QuizArchiveLoad` 或裸列表。"""
    if isinstance(quizzes, QuizArchiveLoad):
        return quizzes.records
    return tuple(quizzes)


def build_report(
    history: HistoryLoad | Sequence[RunRecord],
    quizzes: QuizArchiveLoad | Sequence[QuizRecord],
    *,
    now: datetime | None = None,
) -> StudyReport:
    """把运行历史 + 弹题归档聚合成一份 :class:`StudyReport`（纯函数，不碰磁盘）。

    聚合口径：

    * 课程按 ``course_title`` 合并（``None`` / 空串合并成「未命名课程」），
      只在弹题归档里出现过的课程也会列出来（没跑过 ≠ 没有题）；
    * 完成 / 失败课时、时长来自 runs；时间线按「开始那天」汇总；
    * 正确率只数**可判定**的题（见模块 docstring 的口径说明）；
    * 课程按课程名排序，保证同一份数据每次渲染顺序一致。

    Args:
        history: :func:`load_history` 的结果，或一批 :class:`RunRecord`。
        quizzes: :func:`load_quiz_archive` 的结果，或一批 :class:`QuizRecord`。
        now: 报告生成时刻（测试注入固定值）；``None`` 取当前 UTC 时间，naive 视为 UTC。

    Returns:
        可直接渲染 / 序列化的报告对象。
    """
    runs = _as_runs(history)
    records = _as_quizzes(quizzes)
    generated_at = now if now is not None else datetime.now(UTC)
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=UTC)

    buckets: dict[str, _Bucket] = {}
    for run in runs:
        buckets.setdefault(_course_key(run.course_title), _Bucket()).runs.append(run)
    for record in records:
        buckets.setdefault(_course_key(record.course_title), _Bucket()).quizzes.append(record)

    courses = tuple(_course_report(key, bucket) for key, bucket in sorted(buckets.items()))
    quiz_correct = sum(course.quiz_correct for course in courses)
    quiz_graded = sum(course.quiz_graded for course in courses)
    totals = ReportTotals(
        course_count=len(courses),
        run_count=len(runs),
        day_count=len({day.day for course in courses for day in course.timeline}),
        lessons_done=sum(course.lessons_done for course in courses),
        lessons_failed=sum(course.lessons_failed for course in courses),
        total_seconds=sum(course.total_seconds for course in courses),
        quiz_total=sum(course.quiz_total for course in courses),
        quiz_correct=quiz_correct,
        quiz_graded=quiz_graded,
        quiz_accuracy=_accuracy(quiz_correct, quiz_graded),
    )
    return StudyReport(generated_at=generated_at, courses=courses, totals=totals)


# ---------------------------------------------------------------------------
# 纯函数层 4：Markdown 渲染（界面「导出」与 CSV 之外的第三种出口）
# ---------------------------------------------------------------------------


def _fmt_duration(seconds: float) -> str:
    """秒 → 中文时长（``1 小时 5 分`` / ``12 分 30 秒`` / ``45 秒``）。"""
    total = int(round(max(seconds, 0.0)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒" if secs else f"{minutes} 分"
    return f"{secs} 秒"


def _fmt_accuracy(correct: int, graded: int) -> str:
    """正确率文案：分母为 0 时明说「判不了」，不写 0%。"""
    if graded <= 0:
        return "—（没有可判定的弹题）"
    return f"{correct / graded * 100:.1f}%（{correct}/{graded} 题可判定）"


def _fmt_date(value: datetime | None) -> str:
    """时刻 → ``2026-12-16 15:40``（无时区换算：按归档里写的那个时区显示）。"""
    return value.strftime("%Y-%m-%d %H:%M") if value is not None else "—"


def _cell(text: str) -> str:
    """表格单元转义：竖线会截断表格、换行会截断行。"""
    return " ".join(str(text).split()).replace("|", "\\|")


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """拼一张 Markdown 表格（表头 + 分隔行 + 数据行）。"""
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    lines.extend("| " + " | ".join(_cell(value) for value in row) + " |" for row in rows)
    return lines


def _totals_rows(totals: ReportTotals) -> list[tuple[str, str]]:
    """「总览」表格的数据行。"""
    return [
        ("课程数", str(totals.course_count)),
        ("运行次数", str(totals.run_count)),
        ("学习天数", str(totals.day_count)),
        ("完成课时", str(totals.lessons_done)),
        ("失败课时", str(totals.lessons_failed)),
        ("学习时长", _fmt_duration(totals.total_seconds)),
        ("弹题", f"{totals.quiz_total} 题"),
        ("答对", f"{totals.quiz_correct} 题"),
        ("正确率", _fmt_accuracy(totals.quiz_correct, totals.quiz_graded)),
    ]


def _course_rows(course: CourseReport) -> list[tuple[str, str]]:
    """「课程小结」表格的数据行。"""
    return [
        ("运行次数", str(len(course.runs))),
        ("完成课时", str(course.lessons_done)),
        ("失败课时", str(course.lessons_failed)),
        ("学习时长", _fmt_duration(course.total_seconds)),
        ("弹题", f"{course.quiz_total} 题"),
        ("答对", f"{course.quiz_correct} 题"),
        ("正确率", _fmt_accuracy(course.quiz_correct, course.quiz_graded)),
    ]


def _summary_sentence(course: CourseReport) -> str:
    """每课一句话小结（人话，表格下面那行）。"""
    if not course.runs and not course.quiz_total:
        return "这门课还没有记录。"
    parts: list[str] = []
    if course.runs:
        parts.append(
            f"共 {len(course.runs)} 轮运行，完成 {course.lessons_done} 节、"
            f"失败 {course.lessons_failed} 节，学习 {_fmt_duration(course.total_seconds)}"
        )
    else:
        parts.append("还没有运行记录")
    if course.quiz_total:
        if course.quiz_graded:
            parts.append(
                f"弹题 {course.quiz_total} 题，答对 {course.quiz_correct} 题"
                f"（正确率 {course.quiz_correct / course.quiz_graded * 100:.1f}%）"
            )
        else:
            parts.append(f"弹题 {course.quiz_total} 题，但都判不了对错")
    else:
        parts.append("没有弹题记录")
    return "；".join(parts) + "。"


def render_markdown(report: StudyReport) -> str:
    """报告 → Markdown 文本（总览 + 每课小结 + 按天时间线；空数据给明确文案）。

    渲染只读 :class:`StudyReport`，不重新聚合 —— 界面与导出文件因此必然一致。
    """
    lines = ["# 学习报告", "", f"生成时间：{_fmt_date(report.generated_at)}"]
    if not report.courses:
        lines.extend(["", NO_DATA_NOTE])
        return "\n".join(lines) + "\n"

    lines.extend(["", "## 总览", "", *_table(("指标", "数值"), _totals_rows(report.totals))])
    for course in report.courses:
        lines.extend(
            [
                "",
                f"## {_cell(course.course_title)}",
                "",
                _summary_sentence(course),
                "",
                *_table(("指标", "数值"), _course_rows(course)),
            ]
        )
        if course.timeline:
            rows = [
                (
                    day.day.isoformat(),
                    str(day.lessons_done),
                    str(day.lessons_failed),
                    _fmt_duration(day.seconds),
                )
                for day in course.timeline
            ]
            lines.extend(["", "**时间线**", "", *_table(("日期", "完成", "失败", "时长"), rows)])
    return "\n".join(lines) + "\n"
