"""弹题归档写入方（P1-1）：把每次弹题自动处理结果追加到 ``userdata/quiz-archive.jsonl``。

读端在 :mod:`core.report`（``load_quiz_archive`` / ``QuizRecord``）与 :mod:`core.export`
（CSV / Anki）；本模块只负责**写**，字段严格按 ``QuizRecord`` schema，一行一条 JSON。

为什么单开一个模块：

* core 不 import app：默认路径 = 仓库根 ``userdata/quiz-archive.jsonl``；调用方（Runner /
  worker）通过参数传入真正的 userdata 文件路径（打包后 exe 旁的 userdata 不由本模块猜）。
* 写归档绝不能影响播放：任何 IO / 序列化异常只记 warning，返回 ``False``。
* 结果无论成功 / 失败都归档；运行期细分状态收敛成 report 的四态
  （answered / answered_with_close / failed / need_human）。

归档字段（一行）::

    {"ts": "2026-12-16T12:00:00+00:00", "course_title": str|null,
     "lesson_title": str|null, "kind": "judge"|"single"|"multiple"|"unknown",
     "question": str, "options": [str], "chosen": [int],
     "correct_answer": str|null, "feedback": str|null,
     "status": "answered"|"answered_with_close"|"failed"|"need_human"}

``chosen`` 是选项下标（0 起），与 ``options`` 对齐（与 ``QuizResult.selected`` 同口径）。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from core.playback.quiz import QuizInfo, QuizResult, QuizStatus
from core.report import QuizArchiveStatus, QuizKind, QuizRecord

__all__ = [
    "DEFAULT_ARCHIVE_FILENAME",
    "DEFAULT_QUIZ_ARCHIVE_PATH",
    "append_quiz_record",
    "archive_status_for",
    "default_quiz_archive_path",
    "quiz_archive_path",
    "record_from_result",
    "write_quiz_result",
]

LOGGER = logging.getLogger(__name__)

#: 归档文件名（读端 core.report / app 组件共用同一名字）。
DEFAULT_ARCHIVE_FILENAME: Final = "quiz-archive.jsonl"
#: 仓库根（``core/quiz_archive.py`` 的上一级）。
REPO_ROOT: Final = Path(__file__).resolve().parents[1]
#: 默认 userdata 目录（源码运行时 = 仓库根 userdata；打包后由调用方传真实路径）。
DEFAULT_USERDATA_DIR: Final = REPO_ROOT / "userdata"
#: 没有传路径时使用的默认归档文件。
DEFAULT_QUIZ_ARCHIVE_PATH: Final = DEFAULT_USERDATA_DIR / DEFAULT_ARCHIVE_FILENAME

#: 运行期细分状态 → 归档四态。只有明确答上的两条算 answered；``need_human`` 显式转人工；
#: 其余（点选/提交失败、关闭失败、关闭/重载后未作答、异常）都归 failed（没答上）。
_STATUS_MAP: Final[dict[str, QuizArchiveStatus]] = {
    QuizStatus.ANSWERED.value: QuizArchiveStatus.ANSWERED,
    QuizStatus.ANSWERED_WITH_CLOSE.value: QuizArchiveStatus.ANSWERED_WITH_CLOSE,
    QuizStatus.NEED_HUMAN.value: QuizArchiveStatus.NEED_HUMAN,
}


def default_quiz_archive_path() -> Path:
    """默认归档路径：仓库根 ``userdata/quiz-archive.jsonl``。"""
    return DEFAULT_QUIZ_ARCHIVE_PATH


def quiz_archive_path(userdata_dir: str | Path | None = None) -> Path:
    """由 userdata 目录得到归档文件路径；``None`` 回落到仓库 ``userdata``。

    ``userdata_dir`` 本身若已经是 ``quiz-archive.jsonl`` 文件路径则原样返回（方便调用方直传）。
    """
    if userdata_dir is None:
        return default_quiz_archive_path()
    base = Path(userdata_dir)
    if base.name == DEFAULT_ARCHIVE_FILENAME or base.suffix.lower() == ".jsonl":
        return base
    return base / DEFAULT_ARCHIVE_FILENAME


def archive_status_for(status: QuizStatus | str | None) -> QuizArchiveStatus:
    """运行期 QuizStatus → 归档四态（未见过的一律 failed）。"""
    text = getattr(status, "value", status)
    return _STATUS_MAP.get(str(text), QuizArchiveStatus.FAILED)


def record_from_result(
    result: QuizResult,
    *,
    quiz: QuizInfo | None = None,
    course_title: str | None = None,
    lesson_title: str | None = None,
    ts: datetime | None = None,
) -> QuizRecord:
    """把一次 ``QuizResult`` 转成 ``QuizRecord``（纯函数，不写盘）。

    优先用 ``result.quiz``（作答/提交后重新探测到的最新快照，带平台判题反馈），
    没有就退回调用方传入的 ``quiz``。字段缺失一律用 schema 兜底值，不抛异常。
    """
    info = getattr(result, "quiz", None) or quiz
    kind = QuizKind.UNKNOWN
    question = ""
    options: tuple[str, ...] = ()
    correct_answer: str | None = None
    feedback: str | None = None
    if info is not None:
        try:
            kind = QuizKind(str(getattr(info.kind, "value", info.kind)))
        except ValueError:
            kind = QuizKind.UNKNOWN
        question = " ".join(str(getattr(info, "question", "") or "").split())
        if not question:
            # 多题快照没有扁平 question 时，用各题题干拼起来（至少保住可检索文本）
            stems = [str(getattr(q, "stem", "") or "").strip() for q in getattr(info, "questions", ())]
            question = " ".join(stem for stem in stems if stem)
        options = tuple(str(getattr(option, "text", "") or "") for option in getattr(info, "options", ()))
        correct_answer = getattr(info, "correct_answer", None) or None
        feedback = getattr(info, "feedback_text", None) or None
    chosen: list[int] = []
    for index in getattr(result, "selected", ()) or ():
        try:
            chosen.append(int(index))
        except (TypeError, ValueError):
            continue
    return QuizRecord(
        ts=ts or datetime.now(UTC),
        course_title=course_title or None,
        lesson_title=lesson_title or None,
        kind=kind,
        question=question,
        options=options,
        chosen=tuple(chosen),
        correct_answer=(str(correct_answer).strip() or None) if correct_answer is not None else None,
        feedback=(str(feedback).strip() or None) if feedback is not None else None,
        status=archive_status_for(getattr(result, "status", None)),
    )


def append_quiz_record(
    record: QuizRecord | Mapping[str, Any],
    path: str | Path | None = None,
) -> bool:
    """追加一条归档（一行 JSON + ``\n``）；成功返回 ``True``，任何失败只警告返回 ``False``。

    写前用 ``QuizRecord`` 再校验一次（调用方传 mapping 时也能被 schema 归一化）。
    ``path=None`` 用仓库默认 ``userdata/quiz-archive.jsonl``。写入是追加，不覆盖旧归档；
    父目录不存在会创建。
    """
    target = Path(path) if path is not None else default_quiz_archive_path()
    try:
        if isinstance(record, QuizRecord):
            validated = record
        else:
            validated = QuizRecord.model_validate(record)
        payload = validated.model_dump(mode="json")
        line = json.dumps(payload, ensure_ascii=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
    except (OSError, ValueError, TypeError, ValidationError) as err:
        LOGGER.warning("写入弹题归档失败（不影响播放）：%s", err)
        return False
    except Exception as err:  # noqa: BLE001 - 归档是旁路，绝不能影响播放循环
        LOGGER.warning("写入弹题归档出现未分类异常（忽略）：%s", err)
        return False
    LOGGER.debug("弹题归档已追加：%s → %s", validated.status.value, target)
    return True


def write_quiz_result(
    result: QuizResult,
    *,
    quiz: QuizInfo | None = None,
    course_title: str | None = None,
    lesson_title: str | None = None,
    path: str | Path | None = None,
    ts: datetime | None = None,
) -> QuizRecord | None:
    """一次调用完成「QuizResult → QuizRecord → 追加归档」；失败返回 ``None``（不抛）。"""
    try:
        record = record_from_result(
            result,
            quiz=quiz,
            course_title=course_title,
            lesson_title=lesson_title,
            ts=ts,
        )
    except Exception as err:  # noqa: BLE001 - 构造失败只是少一条归档
        LOGGER.warning("构造弹题归档记录失败（忽略）：%s", err)
        return None
    if not append_quiz_record(record, path):
        return None
    return record
