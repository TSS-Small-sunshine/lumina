'''整门课连跑 CLI（T14 / M2）：计划表 → 逐节连跑 → 汇总表 → 事件落盘。

用法（在仓库根执行）::

    # 1) 先干跑：只打印计划表（序号/编号/标题/时长/已完成/预计耗时），不激活、不播放
    uv run python tools/learn_course.py --url "<课程播放页 URL>" --dry-run

    # 2) 真跑：学习模式，只跑待学课时，逐节播到平台 100%
    uv run python tools/learn_course.py --url "<课程播放页 URL>"

    # 3) 复习模式 + 指定起点 + 只跑 3 节 + 单次最多 40 分钟
    uv run python tools/learn_course.py --url "<课程播放页 URL>" --mode review \
        --start-from 2.1 --max-lessons 3 --limit-minutes 40

本 CLI 只做**编排**，M1 已真机验收的链路一行都不重写::

    会话/登录态 → learn_one._ensure_login（core.session + core.auth）
    打开课程页 → learn_one._open_course_page
    课型识别   → learn_one._detect_adapter（core.platform.registry）
    单节播放   → core.playback.lesson_runner.learn_lesson
    整门编排   → core.runner.Runner（筛选/起点/失败隔离/时长上限/事件）

参数语义：

* ``--mode learn``（默认，D19）/ ``review``：学习模式跳过 ``platform_progress >= 100``
  或 ``is_complete`` 的课时；复习模式全量重跑；
* ``--start-from``：纯数字 = 目录内扁平序号（0 起）；含点号 = 平台 ``sort_no``（如 ``1.2``）；
  指到已完成的课时时，从它之后第一个待学课时开始；
* ``--limit-minutes``：单次总时长上限（分钟）；到点**正常结束**（不是失败），退出码 0；
  单课上限另给 ``--limit-course-minutes``（可选）；
* ``--dry-run``：只采目录 + 打印计划表，不 activate、不播放、不写事件文件。

产物（``--out``，默认仓库下 ``_诊断/run-<时间戳>/``）：

* ``events.jsonl`` —— 与 UI / 诊断包同一份事件契约（:mod:`core.events`，一行一条）；
  每节 ``lesson.start`` → ``lesson.done`` / ``lesson.failed``，每门课 ``course.done``，
  整轮 ``run.finished``。

退出码：0 全部完成或时长上限正常结束；1 其它错误；2 需要登录但等待超时；
        3 课型未识别；4 课时选择为空；5 连续失败达到上限而停止。
'''

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import unicodedata
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_TOOLS_DIR: Final = _REPO_ROOT / 'tools'
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import learn_one  # noqa: E402

from core.diagnose.snapshot import redact_url  # noqa: E402
from core.events import CallbackSink, EventUnion, RunMode  # noqa: E402
from core.platform.base import Catalog, Lesson  # noqa: E402
from core.playback.lesson_runner import PlaybackConfig, learn_lesson  # noqa: E402
from core.runner import RunConfig, Runner, RunState, RunStopCause  # noqa: E402
from core.session import (  # noqa: E402
    DEFAULT_PROFILE_DIR,
    BrowserSession,
    SessionConfig,
    default_state_path,
)

if TYPE_CHECKING:
    from core.platform.registry import Registry

__all__ = [
    'EXIT_CONSECUTIVE_FAILURES',
    'EXIT_EMPTY_PLAN',
    'EXIT_ERROR',
    'EXIT_LOGIN_TIMEOUT',
    'EXIT_OK',
    'EXIT_UNRECOGNIZED',
    'EVENTS_FILENAME',
    'build_parser',
    'main',
    'run_course',
]

#: 全部完成，或因时长上限正常结束。
EXIT_OK: Final = 0
#: 其它错误：参数非法、浏览器起不来、课程页打不开、目录采集失败等。
EXIT_ERROR: Final = 1
#: 需要登录但等待人工登录超时（含 --headless 下无法人工登录）。
EXIT_LOGIN_TIMEOUT: Final = 2
#: 课型未识别：URL 没命中任何已知课型。
EXIT_UNRECOGNIZED: Final = 3
#: 课时选择为空：学习模式全已完成，或 --start-from 指到不存在的课时。
EXIT_EMPTY_PLAN: Final = 4
#: 连续失败达到上限，停止整轮。
EXIT_CONSECUTIVE_FAILURES: Final = 5

#: 人工登录等待上限（秒），与 core.auth.DEFAULT_LOGIN_TIMEOUT_S 对齐。
DEFAULT_LOGIN_TIMEOUT_S: Final = 300.0
#: 默认倍速（需求 C1：≤1.8；再大会被 PlaybackConfig 夹回去）。
#: 默认倍速：与 ``tools/learn_one.py`` 的 DEFAULT_RATE 保持一致（2026-12-16 起 1.5）。
#: 平台进度按墙钟计，1.8 不会更省时间，反而更容易把回退预算打爆。
DEFAULT_RATE: Final = 1.5
#: 默认输出根目录（相对仓库根；``_诊断/`` 属于项目容器层，不进仓库）。
DEFAULT_OUT_ROOT: Final = _REPO_ROOT / '_诊断'
#: 事件文件名（与 UI / 诊断包同一份 JSONL 契约）。
EVENTS_FILENAME: Final = 'events.jsonl'

#: 计划表表头。
_PLAN_HEADERS: Final = ('序号', '编号', '标题', '时长', '已完成', '预计耗时')
#: 计划表标题列的最大显示宽度（超出用 … 截断）。
_TITLE_WIDTH: Final = 26
#: 汇总表最多逐条列几个失败。
_MAX_FAILED_DETAILS: Final = 8

#: 结束原因 → 人话标签（汇总表用）。
_CAUSE_LABEL: Final[dict[RunStopCause, str]] = {
    RunStopCause.COMPLETED: '全部完成',
    RunStopCause.TIME_LIMIT: '到达时长上限，正常结束',
    RunStopCause.USER_STOPPED: '用户停止',
    RunStopCause.CONSECUTIVE_FAILURES: '连续失败达到上限，已停止',
    RunStopCause.EMPTY_PLAN: '课时选择为空',
    RunStopCause.NO_COURSES: '没有可跑的课程',
    RunStopCause.UNSUPPORTED: '课型未识别',
    RunStopCause.FATAL_ERROR: '运行失败',
}


def _print(message: str = '') -> None:
    '''统一输出（复用 learn_one：flush + Windows 控制台 errors=replace）。'''
    learn_one._print(message)


def _display_width(text: str) -> int:
    '''终端显示宽度（中文/全角算 2 列，ASCII 算 1 列）。'''
    return sum(2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    '''按显示宽度右补空格（表头/单元格对齐用）。'''
    return text + ' ' * max(width - _display_width(text), 0)


def _clip(text: str, width: int) -> str:
    '''按显示宽度截断（超长补 …）。'''
    if _display_width(text) <= width:
        return text
    kept = ''
    used = 0
    for ch in text:
        step = 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1
        if used + step > width - 1:
            break
        kept += ch
        used += step
    return kept + '…'


def _format_clock(seconds: float | None) -> str:
    '''秒 → m:ss / h:mm:ss（``None`` 打「未知」，绝不用 0 冒充）。'''
    if seconds is None:
        return '未知'
    total = int(round(max(seconds, 0.0)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f'{hours}:{minutes:02d}:{secs:02d}'
    return f'{minutes}:{secs:02d}'


def _format_minutes(seconds: float | None) -> str:
    if seconds is None:
        return '未知'
    return f'{max(seconds, 0.0) / 60.0:.1f} 分钟'


def _lesson_state_text(lesson: Lesson) -> str:
    '''计划表「已完成」列：已完成 / 平台百分比 / 读不到。'''
    if lesson.is_complete:
        return '已完成'
    if lesson.platform_progress is not None:
        return f'{lesson.platform_progress:.0f}%'
    return '未读'


def _estimate_seconds(lesson: Lesson, rate: float) -> float | None:
    '''预计耗时 = 平台时长 / 倍速（没有平台时长返回 ``None``）。'''
    if lesson.duration_s is None:
        return None
    return lesson.duration_s / max(rate, 0.01)


def _print_plan(plan: tuple[Lesson, ...], catalog: Catalog, config: RunConfig, rate: float) -> None:
    '''打印计划表：序号 / 编号 / 标题 / 时长 / 已完成 / 预计耗时（+ 合计）。'''
    mode_label = '学习模式' if config.mode is RunMode.LEARN else '复习模式'
    header = f'  计划：{len(plan)} 节（{mode_label}'
    if config.start_position is not None:
        header += f'；起点 {config.start_position}'
    if config.max_lessons is not None:
        header += f'；最多 {config.max_lessons} 节'
    if config.limit_total_minutes is not None:
        header += f'；总时长上限 {config.limit_total_minutes:g} 分钟'
    if config.limit_course_minutes is not None:
        header += f'；单课上限 {config.limit_course_minutes:g} 分钟'
    header += '）'
    if config.mode is RunMode.LEARN:
        completed = sum(1 for lesson in catalog.lessons if learn_one_done(lesson))
        if completed:
            header += f'；已跳过 {completed} 节已完成'
    _print(header)
    rows: list[tuple[str, ...]] = [tuple(_PLAN_HEADERS)]
    expected_total = 0.0
    unknown_count = 0
    for position, lesson in enumerate(plan, start=1):
        estimate = _estimate_seconds(lesson, rate)
        if estimate is None:
            unknown_count += 1
            estimate_text = '未知'
        else:
            expected_total += estimate
            estimate_text = _format_minutes(estimate)
        rows.append(
            (
                str(position),
                lesson.sort_no or f'#{lesson.index}',
                _clip(lesson.title, _TITLE_WIDTH),
                _format_clock(lesson.duration_s),
                _lesson_state_text(lesson),
                estimate_text,
            )
        )
    widths = [max(_display_width(row[column]) for row in rows) for column in range(len(_PLAN_HEADERS))]
    for row in rows:
        cells = [_pad(cell, widths[column]) for column, cell in enumerate(row)]
        _print('  ' + '  '.join(cells).rstrip())
    tail = f'  合计：{len(plan)} 节，预计 {_format_minutes(expected_total)}（按 {rate:g} 倍速'
    if unknown_count:
        tail += f'；另有 {unknown_count} 节平台时长未知，未计入'
    tail += '）'
    _print(tail)


def learn_one_done(lesson: Lesson) -> bool:
    '''平台口径的已完成（与 core.runner 的筛选规则一致：完成标记 或 进度 >= 100）。'''
    if lesson.is_complete:
        return True
    return lesson.platform_progress is not None and lesson.platform_progress >= 100.0


class _RunLog:
    '''事件同时落 ``events.jsonl`` 与控制台（逐节进度行，每行 flush）。'''

    __slots__ = ('_events', '_handle', '_seen_start', '_started_at', '_total', 'path')

    def __init__(self, path: Path, total: int = 0) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = path.open('w', encoding='utf-8', newline='\n')
        self._events: list[EventUnion] = []
        self._total = total
        self._seen_start = 0
        self._started_at: dict[int, float] = {}

    def set_total(self, total: int) -> None:
        '''计划表算出来后回填总节数（进度行显示 [i/N]）。'''
        self._total = total

    def emit(self, event: EventUnion) -> None:
        self._events.append(event)
        self._handle.write(event.to_jsonl() + '\n')
        self._handle.flush()
        self._print_event(event)

    def sink(self) -> CallbackSink:
        '''事件出口（传给 Runner 的 EventSink）。'''
        return CallbackSink(self.emit)

    @property
    def events(self) -> tuple[EventUnion, ...]:
        return tuple(self._events)

    def close(self) -> None:
        try:
            self._handle.close()
        except OSError:
            pass

    def __len__(self) -> int:
        return len(self._events)

    def _progress_prefix(self) -> str:
        self._seen_start += 1
        total = str(self._total) if self._total else '?'
        return f'  [{self._seen_start}/{total}]'

    def _print_event(self, event: EventUnion) -> None:
        kind = event.kind
        if kind == 'lesson.start':
            index = getattr(event, 'lesson_index', 0)
            self._started_at[index] = time.monotonic()
            title = getattr(event, 'lesson_title', '') or ''
            _print(f'{self._progress_prefix()} 开始：{title}')
            return
        if kind == 'lesson.done':
            index = getattr(event, 'lesson_index', 0)
            elapsed = time.monotonic() - self._started_at.get(index, time.monotonic())
            progress = getattr(event, 'platform_progress', None)
            duration = getattr(event, 'duration_s', 0.0) or 0.0
            _print(
                f'          完成：平台 {learn_one._format_progress(progress)}，'
                f'视频 {duration:.0f}s，本课耗时 {elapsed:.1f}s'
            )
            return
        if kind == 'lesson.failed':
            reason = getattr(event, 'reason', '')
            detail = getattr(event, 'detail', '') or ''
            _print(f'          失败：{reason} —— {detail}（已记录，继续下一节）')
            return
        if kind == 'course.done':
            total = getattr(event, 'total', 0)
            completed = getattr(event, 'completed', 0)
            failed = getattr(event, 'failed', 0)
            duration = getattr(event, 'duration_s', 0.0) or 0.0
            not_run = max(total - completed - failed, 0)
            _print(
                f'  课程结束：完成 {completed}/{total}，失败 {failed}，'
                f'未跑 {not_run}，本课用时 {duration:.1f}s'
            )
            return
        if kind == 'run.finished':
            return
        _print(f'  · {learn_one._describe_event(event)}')


def _resolve_output_dir(raw: Path | None) -> Path:
    '''输出目录：默认仓库下 ``_诊断/run-<时间戳>``。'''
    if raw is not None:
        return learn_one._resolve_path(raw, DEFAULT_OUT_ROOT)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    return DEFAULT_OUT_ROOT / f'run-{stamp}'


def _exit_code(state: RunState) -> int:
    '''RunState.stop_cause → CLI 退出码。'''
    cause = state.stop_cause
    if cause is RunStopCause.CONSECUTIVE_FAILURES:
        return EXIT_CONSECUTIVE_FAILURES
    if cause in (
        RunStopCause.COMPLETED,
        RunStopCause.TIME_LIMIT,
        RunStopCause.USER_STOPPED,
        RunStopCause.BROWSER_CLOSED,
    ):
        return EXIT_OK
    if cause in (RunStopCause.EMPTY_PLAN, RunStopCause.NO_COURSES):
        return EXIT_EMPTY_PLAN
    if cause is RunStopCause.UNSUPPORTED:
        return EXIT_UNRECOGNIZED
    return EXIT_ERROR


def _print_summary(state: RunState, log: _RunLog) -> None:
    '''汇总表：完成 / 失败 / 跳过 / 未跑 / 总耗时 / 结束原因 / 失败明细。'''
    _print('')
    _print('[6/6] 汇总表')
    planned = state.lessons_planned
    done = state.lessons_done
    failed = state.lessons_failed
    skipped = state.lessons_skipped
    not_run = max(planned - done - failed - skipped, 0)
    _print(f'  计划 {planned} 节 · 完成 {done} · 失败 {failed} · 跳过 {skipped} · 未跑 {not_run}')
    _print(f'  总耗时：{_format_clock(state.elapsed_s())}')
    cause = state.stop_cause
    cause_text = cause.value if cause is not None else 'unknown'
    label = _CAUSE_LABEL.get(cause, '未知') if cause is not None else '未知'
    _print(f'  结束原因：{cause_text}（{label}）')
    if state.stop_detail:
        _print(f'  说明：{state.stop_detail}')
    _print(f'  事件：{len(log)} 条 → {log.path}')
    failures = [event for event in log.events if event.kind == 'lesson.failed']
    if failures:
        _print(f'  失败明细（{len(failures)} 节）：')
        for event in failures[:_MAX_FAILED_DETAILS]:
            title = getattr(event, 'lesson_title', '') or ''
            reason = getattr(event, 'reason', '')
            detail = getattr(event, 'detail', '') or ''
            _print(f'    · {title}：{reason} —— {detail}')
        rest = len(failures) - _MAX_FAILED_DETAILS
        if rest > 0:
            _print(f'    ...（其余 {rest} 条见 events.jsonl）')


def _print_empty_plan(runner: Runner, catalog: Catalog, config: RunConfig) -> None:
    '''课时选择为空时给出可操作的原因（起点找不到 / 全已完成 / 目录为空）。'''
    start = config.start_position
    if start is not None and runner.resolve_start_position(catalog) is None:
        _print(f'[X] 课时选择为空（退出码 {EXIT_EMPTY_PLAN}）：起点 {start} 在目录里找不到。')
        _print(f'    可用 sort_no（前 10 个）：{learn_one._preview_sort_nos(catalog.lessons)}')
        return
    if config.mode is RunMode.LEARN:
        count = len(catalog.lessons)
        _print(
            f'[X] 课时选择为空（退出码 {EXIT_EMPTY_PLAN}）：学习模式下没有待学课时'
            f'——目录 {count} 节已全部完成。'
        )
        _print('    想重刷请加 --mode review（复习模式会跑全部课时）。')
        return
    _print(f'[X] 课时选择为空（退出码 {EXIT_EMPTY_PLAN}）：目录里没有课时。')


def build_parser() -> argparse.ArgumentParser:
    '''CLI 参数定义（``--help`` 即验收项）。'''
    epilog = '\n'.join(
        [
            '退出码：0=全部完成或时长上限正常结束；1=其它错误；2=登录等待超时；',
            '        3=课型未识别；4=课时选择为空；5=连续失败达到上限。',
            '示例：',
            '  uv run python tools/learn_course.py --url <课程播放页 URL> --dry-run',
            '  uv run python tools/learn_course.py --url <课程播放页 URL>',
            '  uv run python tools/learn_course.py --url <课程播放页 URL> --mode review --max-lessons 3',
        ]
    )
    parser = argparse.ArgumentParser(
        prog='python tools/learn_course.py',
        description=(
            '整门课连跑：开会话 → 登录探针 → 识别课型 → 采目录 → 计划表 → 逐节 learn_lesson '
            '→ 汇总表。--dry-run 只打印计划表。'
        ),
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--url', default=None, metavar='URL', help='课程播放页 URL（必填；缺了以退出码 1 结束）')
    parser.add_argument(
        '--mode',
        choices=('learn', 'review'),
        default='learn',
        help='learn=只跑待学课时（默认，D19）；review=全量重跑',
    )
    parser.add_argument(
        '--start-from',
        dest='start_from',
        default=None,
        metavar='序号|sort_no',
        help='起点：纯数字=目录内扁平序号（0 起）；含点号=平台 sort_no（如 1.2）',
    )
    parser.add_argument(
        '--max-lessons',
        dest='max_lessons',
        type=int,
        default=None,
        metavar='N',
        help='本轮最多跑几节（默认不限）',
    )
    parser.add_argument(
        '--limit-minutes',
        dest='limit_minutes',
        type=float,
        default=None,
        metavar='MINUTES',
        help='单次总时长上限（分钟）；到点正常结束，退出码 0',
    )
    parser.add_argument(
        '--limit-course-minutes',
        dest='limit_course_minutes',
        type=float,
        default=None,
        metavar='MINUTES',
        help='单门课时长上限（分钟，可选）',
    )
    parser.add_argument(
        '--max-consecutive-failures',
        dest='max_consecutive_failures',
        type=int,
        default=2,
        metavar='N',
        help='连续失败多少节就停止整轮（默认 2；0=不因连续失败停）',
    )
    parser.add_argument('--profile', type=Path, default=None, help='用户数据目录（默认 userdata/browser-profile；相对路径按仓库根解析）')
    parser.add_argument('--state', type=Path, default=None, help='登录态文件（默认按 --profile 推导）')
    parser.add_argument('--channel', choices=('msedge', 'chrome'), default='msedge', help='浏览器通道（默认 msedge）')
    parser.add_argument('--headless', action='store_true', help='无头模式；需要人工登录时不可用（会以退出码 2 退出）')
    parser.add_argument(
        '--login-timeout',
        '--wait-login',
        dest='login_timeout',
        type=float,
        default=DEFAULT_LOGIN_TIMEOUT_S,
        metavar='SECONDS',
        help='等待人工登录的秒数上限（默认 300）',
    )
    parser.add_argument(
        '--rate',
        type=float,
        default=DEFAULT_RATE,
        help='倍速（默认 1.5；交给 PlaybackConfig 夹进 0.5~1.8；平台按墙钟计时，调高不会更省时间）',
    )
    parser.add_argument('--no-mute', action='store_true', help='不静音（默认静音播放）')
    parser.add_argument('--dry-run', action='store_true', help='只打印计划表：不激活、不播放、不写事件文件')
    parser.add_argument('--out', type=Path, default=None, help='输出目录（默认仓库下 _诊断/run-<时间戳>）')
    parser.add_argument(
        '--log-level',
        default='INFO',
        metavar='LEVEL',
        help='日志级别（DEBUG/INFO/WARNING/ERROR，默认 INFO）；core 层诊断行（倍速/自愈/人工等待）靠它输出',
    )
    return parser


def _validate_args(args: argparse.Namespace) -> str | None:
    '''参数校验：返回错误文案；``None`` 表示通过。'''
    raw_url = getattr(args, 'url', None)
    if raw_url is None or not str(raw_url).strip():
        return '必须给 --url（课程播放页链接；示例见 --help 结尾）'
    url = str(raw_url).strip()
    if not url.lower().startswith(('http://', 'https://')):
        return f'--url 不是合法 http(s) 链接：{raw_url}'
    if args.mode not in ('learn', 'review'):
        return f'--mode 只能是 learn 或 review：{args.mode}'
    if args.login_timeout <= 0:
        return f'--login-timeout 必须为正数：{args.login_timeout}'
    if args.rate <= 0:
        return f'--rate 必须为正数：{args.rate}'
    if args.max_lessons is not None and args.max_lessons <= 0:
        return f'--max-lessons 必须为正数或省略：{args.max_lessons}'
    for name in ('limit_minutes', 'limit_course_minutes'):
        value = getattr(args, name)
        if value is not None and value <= 0:
            flag = name.replace('_', '-')
            return f'--{flag} 必须为正数或省略：{value}'
    if args.max_consecutive_failures < 0:
        return f'--max-consecutive-failures 不能为负：{args.max_consecutive_failures}'
    if args.start_from is not None and not str(args.start_from).strip():
        return '--start-from 不能是空字符串（纯数字=序号；含点号=sort_no，如 1.2）'
    return None


async def run_course(
    args: argparse.Namespace,
    *,
    session_factory: Any = None,
    registry: Registry | None = None,
    learner: Any = None,
) -> int:
    '''主流程（返回退出码；所有异常都转成可读输出，不往上抛）。

    Args:
        args: CLI 解析出来的参数（:func:`build_parser`）。
        session_factory: 会话工厂（单测注入假会话，完全不启动浏览器）。
        registry: 课型注册表（单测注入假注册表 / 假适配器）。
        learner: 单课时学习函数（单测注入假 learn_lesson，不碰播放器）。
    '''
    learn_one._make_output_safe()
    error = _validate_args(args)
    if error is not None:
        _print(f'[X] {error}')
        return EXIT_ERROR
    out_dir = _resolve_output_dir(args.out)
    # core 层的诊断（rate= / 播放自愈 / 人工等待）只走 LOGGER，先把它接出来（2026-12-16 真机反馈）。
    from core.run_logging import setup_logging

    setup_logging(out_dir / 'run.log', level=str(getattr(args, 'log_level', 'INFO')))
    _print(f"  日志：{out_dir / 'run.log'}（level={getattr(args, 'log_level', 'INFO')}）")
    profile_dir = learn_one._resolve_path(args.profile, DEFAULT_PROFILE_DIR)
    state_path = learn_one._resolve_path(args.state, default_state_path(profile_dir))
    adapter_registry = registry or learn_one.build_default_registry()
    learn = learner or learn_lesson
    factory = session_factory or BrowserSession
    config = RunConfig(
        courses=(str(args.url).strip(),),
        mode=RunMode(args.mode),
        start_from=args.start_from,
        max_lessons=args.max_lessons,
        limit_total_minutes=args.limit_minutes,
        limit_course_minutes=args.limit_course_minutes,
        max_consecutive_failures=args.max_consecutive_failures,
    )
    playback = PlaybackConfig(mute=not args.no_mute, rate=args.rate)
    out_dir.mkdir(parents=True, exist_ok=True)
    _print(f'输出目录：{out_dir}')
    _print(f'用户数据目录：{profile_dir}')
    _print(f'登录态文件：{state_path}')
    _print(f'模式：{args.mode}（' + ('只跑待学课时' if config.mode is RunMode.LEARN else '全量重跑') + '）')
    try:
        session = factory(
            SessionConfig(
                profile_dir=profile_dir,
                channel=args.channel,
                headless=args.headless,
                state_path=state_path,
            )
        )
    except Exception as err:
        _print(f'[X] 创建浏览器会话失败：{type(err).__name__}: {err}')
        return EXIT_ERROR
    log: _RunLog | None = None
    try:
        await session.open()
        page = session.page
        version = session.browser_version or '未知'
        _print(f'[1/6] 浏览器已启动：channel={args.channel} headless={args.headless} 版本={version}')
        injected = learn_one._injected_count(session)
        _print(f'  登录态注入 {injected} 条（{state_path}）')
        if injected == 0:
            _print('  （没有可复用的登录态：首次登录成功后会写入该文件）')
        _print('[2/6] 登录态探针（学生端首页）')
        login_code = await learn_one._ensure_login(page, session, args.login_timeout, args.headless)
        if login_code is not None:
            return login_code
        _print('[3/6] 打开课程播放页并识别课型')
        target_url = str(args.url).strip()
        _print(f'  目标：{redact_url(target_url)}')
        if not await learn_one._open_course_page(page, target_url):
            return EXIT_ERROR
        adapter = learn_one._detect_adapter(
            adapter_registry, (learn_one._page_url(page), target_url)
        )
        if adapter is None:
            _print(f'[X] 课型未识别（退出码 {EXIT_UNRECOGNIZED}）：URL 没命中任何已知课型。')
            _print('    已知课型：' + '、'.join(learn_one.DEFAULT_ADAPTER_IDS))
            return EXIT_UNRECOGNIZED
        _print(f'  课型：{adapter.id} · {adapter.display_name}')
        if args.dry_run:
            runner = Runner(
                config, page=page, adapter=adapter, learner=learn, playback_config=playback
            )
            try:
                catalog = await runner.load_catalog()
            except Exception as err:
                _print(f'[X] 目录采集失败（退出码 {EXIT_ERROR}）：{type(err).__name__}: {err}')
                return EXIT_ERROR
            plan = runner.build_plan(catalog)
            _print('[4/6] 教学计划（dry-run：只看表，不激活、不播放）')
            _print_plan(plan, catalog, config, playback.rate)
            if not plan:
                _print_empty_plan(runner, catalog, config)
                return EXIT_EMPTY_PLAN
            _print('')
            _print('[5/6] dry-run 结束：没有激活课时、没有播放、没有写事件文件。')
            _print('      确认计划没问题就去掉 --dry-run 真跑。')
            return EXIT_OK
        log = _RunLog(out_dir / EVENTS_FILENAME)
        runner = Runner(
            config,
            sink=log.sink(),
            page=page,
            adapter=adapter,
            learner=learn,
            playback_config=playback,
        )
        _print('[4/6] 采集目录并生成计划')
        try:
            catalog = await runner.load_catalog()
        except Exception as err:
            _print(f'[X] 目录采集失败（退出码 {EXIT_ERROR}）：{type(err).__name__}: {err}')
            return EXIT_ERROR
        plan = runner.build_plan(catalog)
        log.set_total(len(plan))
        _print_plan(plan, catalog, config, playback.rate)
        if not plan:
            _print_empty_plan(runner, catalog, config)
            return EXIT_EMPTY_PLAN
        _print('')
        _print(
            f'[5/6] 开始连跑：{len(plan)} 节（单节失败自动跳过；'
            f'连续失败上限 {config.max_consecutive_failures}）'
        )
        run_state = await runner.start(catalog=catalog)
        _print_summary(run_state, log)
        return _exit_code(run_state)
    except Exception as err:
        _print(f'[X] 运行失败：{type(err).__name__}: {err}')
        return EXIT_ERROR
    finally:
        if log is not None:
            log.close()
        await session.close()


def main(argv: Sequence[str] | None = None) -> int:
    '''CLI 入口：解析参数并跑一轮「整门课连跑」。'''
    learn_one._make_output_safe()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return asyncio.run(run_course(args))
    except KeyboardInterrupt:
        _print('已取消。')
        return EXIT_ERROR


if __name__ == '__main__':
    raise SystemExit(main())
