"""课中弹题（quiz）：快照探测 → DOM 解析 → 规则作答（默认）/ 可选关闭 → 人工兜底（T18/T23，需求 D3/D4/D5/D08）。

真机事实（2026-12-16 09:01，fixture ``_诊断/quiz-20261216-090147/``，改代码前先读这一段）：

* 弹的是 **AI 随堂练习**：容器 ``.ai-test-question-wrapper``；标题 ``.header-box .tit`` 文本
  「AI随堂练习」；提示「AI 随堂练习的表现不会影响您的课程成绩」（即：关闭不掉也不影响成绩）；
  右上角关闭按钮是 ``.close-box`` 里的 ``svg.icon-close``；外层还套着 ``.el-dialog``，但
  **只认内层容器**——本页 aria-modal 命中 14 个、dialog 类 21 个，按通用弹层抓会抓错（见 meta.json
  的 selector_hits）。
* 结构：题 ``.ques .item``（``.ques-card-box``）→ 题型前缀 ``.type``（如「1、[判断题]」）+ 题干
  ``.question`` → 选项 ``.options .option``（标签 ``.class-question-select`` A/B + 文案 ``.answer``
  对/错）→ 提交按钮 ``.submit-footer .submit-btn``（文本「提交作答」）。
* 选项**没有** input[type=radio/checkbox]（真机 0 命中）：题型只能从 ``.type`` 前缀或「对/错」文案判。

T21 真机事实（2026-12-16 10:09，``_诊断/quiz-20261216-100935/``，改关闭/解析前必读）：

* 弹层出现**瞬间**容器里的 ``.ques`` 是**空的**（``<div class="ques"></div>``，可见文本只有
  标题 + 「提交作答」）：题目内容是**异步加载**的，T18 抢跑解析必然 0 选项；所以检测后先等
  内容就绪（容器内 ``.ques .item`` / ``.options .option`` > 0），上限 ``QUIZ_READY_WAIT_S``
  （默认 8s；``PlaybackConfig.quiz_ready_wait_s`` 可配）。未就绪也允许继续——关闭不需要内容。
* 同一份证据里 ``selector_hits`` 的 ``.options .option`` = 4，但容器内 0 个：那 4 个在
  **容器外面**（页面其它区域）。所以解析与计数一律用 ``container.locator(...)`` 严格限定在
  容器内部，绝不整页计数（否则会把别处的选项当成这道题的）。
* 关闭按钮 ``.close-box`` 在内容没就绪时也在，所以「内容未就绪」不阻止关闭尝试。
* 真机点 ``.close-box`` 后 5s 弹层没消失（可能是内容未就绪 / 关闭按钮作用域 / 遮挡）：关闭
  必须逐级升级（``.close-box`` → ``svg.icon-close`` → ``Escape`` → 容器外遮罩），全失败且是
  AI 随堂练习 → **重载课程页 + 重新激活当前课时**续播（进度在服务端，每课时最多一次），
  重载后弹层仍在才转人工——别再无谓地等人工 300s（11 分钟白跑）。
  **T23 更正**：这套关闭策略对 AI 练习彻底失败（2026-12-16 12:10 的 8 次点击全无效且触发
  平台重绘），所以 AI 练习不再关闭、直接作答；四级策略只保留给显式开启关闭的普通弹题。
* T17 的启发式（找标题节点再向上找容器）在真机把整个 ``.ques .item`` 当成了 1 个选项（meta.json 的
  options 只有一条、题干是「AI随堂练习」），所以「点第一个选项」点的是整道题——这是「点选选项 0 …
  2 次后仍然是未选中状态」的根因之一；另一个根因是 DOM 合成点击被平台拦（见下条）。

T24 真机事实（2026-12-16 13:14，``_诊断/run-20261216-131441/run.log``，改成功判据前必读）：

* 弹题：点选选项 0（A、对）**3 次**后日志仍判「未选中（平台没接收这次点击）」→ 转人工、
  白等 183.4s；可同一时刻用户截图里 A 已经是选中样式（蓝色圆点）——平台用**样式/伪元素**
  表达选中，``class`` 不变、``aria-checked`` / ``checked`` 也读不到。也就是说 T23 的
  「selected class 校验」把真成功误判成了失败。
* 由此定下 T24 成功判据：**提交 + 弹层消失**。选中态只剩诊断意义（写进日志 / dump 的
  info 字段），**绝不**再作为拒绝理由；点选失败只剩「真实鼠标点不出去」（命中被遮挡 /
  句柄失效 / 鼠标异常）。
* 提交后弹层没消失 → 重新探测一次并重试提交 1 次（共 2 次）；仍不消失才 NOT_DISMISSED
  转人工。

T26 真机事实（2026-12-16 13:43~13:54，``_诊断/run-20261216-134350/run.log``，改提交后流程前必读）：

* 答错场景（同一轮第一节，4 选 1，规则永远点第一个选项 → 答错）：第一次点「提交作答」后
  10s 弹层没消失 → 重新探测后提交按钮**已经变成「已提交」（禁用态）** → T24 的「重试提交」
  第二次点的是一个禁用按钮（无效点击）→ 白等 35s，最后靠用户手动点右上角 × 关闭。
  用户截图：弹层显示「回答错误 正确答案: C」，底部按钮「已提交」，右上角 × 仍在。
* 答对场景（同一轮第二节，判断题 2 选项）：提交后 6.6s 弹层**自己消失**（平台答对自动关）。
* 结论：提交后弹层会不会自己消失**取决于平台判题结果**（答对自动关；答错留在反馈页）。
  所以提交后必须分三段判：先等自动消失（上限 4s）→ 还在就看提交按钮状态
  （文本含「已提交」/ disabled / aria-disabled = **平台已收下答案**）→ 这时唯一出口是
  **显式点右上角 ×**（``.close-box`` 优先、``svg.icon-close`` 次之，重探句柄 + 命中测试），
  关闭成功才算 ``ANSWERED_WITH_CLOSE``；点关不动就重试 1 次，仍失败才 NOT_DISMISSED 转人工。
  提交按钮仍是「提交作答」可点 = 第一次提交**没被平台接受** → 才保留 T24 的「重试提交 1 次」。
* 这条「点 ×」与 T23 的「AI 练习绝不点关闭」不冲突：T23 是**提交前**点关闭（会把可作答的
  选项句柄捣碎），T26 是**提交后**弹层已经变成反馈页、弹层本身成了唯一残留物。
* 平台反馈（「回答错误」「正确答案」「回答正确」）解析进 :class:`QuizInfo` 的
  ``feedback_text`` / ``correct_answer``，写日志与 dump meta：规则作答永远点第一个选项，
  这批反馈就是「规则作答准确率」的原始数据。

反爬（``_方案/spec/overlays.yaml`` 的 anti_bot_click 段 + wisdom 激活链路的真机结论）：

* DOM 合成点击（``element.click`` / ``locator.click`` 这套 API）触发的合成事件
  （``isTrusted=false``）在本平台会被拦：
  轻则点了没反应，重则触发校验把主框架踢回门户；
* 所以本模块**所有**点选/提交/关闭都走 ``page.mouse.click(坐标)``（CDP 真实鼠标事件，
  ``isTrusted=true``），并且点之前用 ``elementFromPoint`` 做命中测试：点击点被别的元素挡住
  （遮罩/浮层）就明确返回 CLICK_BLOCKED，绝不闷头点下去。

策略（顺序即优先级；T23 真机 2026-12-16 12:10 后重排，改策略前必读 ``_诊断/run-20261216-120300``）：

1. **AI 随堂练习**（容器/标题命中）→ **绝不再尝试关闭**，直接真实鼠标作答 + 提交：
   真机 4 种关闭策略 × 2 轮共 8 次点击**全部无效**（弹层仍在），而且点击过程触发平台重绘，
   把选项节点换掉——后续点选直接报「已不在 DOM 上（弹层被平台重绘）」。平台本意就是
   「提交作答」后自己关闭弹层，所以直接作答才是正解（点选/提交前都重新探测，见下）；
2. **非 AI 练习的普通弹题**（默认）→ 走同一条作答路径（单选/未知选第一个、多选全选、
   判断选「对」），**默认不做任何关闭点击**（T23 口径：两种弹题都默认直接作答；需求基线 D08
   「弹题自动作答默认开启」）；
3. 只有显式 ``prefer_close_non_ai=True``（``PlaybackConfig.quiz_prefer_close_non_ai``，默认 False）
   时普通弹题才**先尝试关闭**：保留 T21 的四级关闭策略（``.close-box`` → ``svg.icon-close`` →
   ``Escape`` → 容器外遮罩；每步最多 2s 确认消失、整轮最多 2 轮），且**每条策略执行前重新探测
   容器**（平台重绘后旧句柄/旧几何都会失效）；关闭全失败 → **重载课程页 + 重新激活当前课时**
   续播（``reload_resume`` 回调，每课时最多一次）；重载失败/没有重载能力 →
   **回到作答前重新探测弹层**再走规则作答（防陈旧状态）。

设计约束：

* 所有等待都有上限（D3）：等弹层消失 QUIZ_DISMISS_TIMEOUT_S（10s）、关闭后等消失
  QUIZ_CLOSE_TIMEOUT_S（5s）、轮询 QUIZ_POLL_S（0.5s）、单次真实鼠标点击 QUIZ_CLICK_TIMEOUT_MS（3s）；
* 不静默失败：解析不到选项 / 点选被拦 / 句柄失效（平台重绘）/ 没提交入口 / 提交后弹层
  不消失 / 异常，都返回带人话 reason 的 QuizResult（NEED_HUMAN / CLICK_BLOCKED /
  CLICK_FAILED / STALE / REDRAWN / SUBMIT_FAILED / NOT_DISMISSED / ERROR），由上层决定续播还是
  发 human.required 转人工（D5）；失败原因**分级**：STALE = 快照句柄失效、重新探测也拿不到；
  REDRAWN = 重新探测到弹层还在但结构被平台重绘（选项全没了/对不上），不再闷头点旧节点；
  **T24**：选中态读不到（selected class / aria / checked 都没有）**不再**是失败理由——
  成功只由「提交 + 弹层消失」判；
* 解析不到选项 → NEED_HUMAN，绝不「随便点一个」然后假装成功。

探测实现（为什么不是「一步 evaluate 出结果」）：

* ``QUIZ_PROBE_JS`` 只做**通用 DOM 快照**：按选择器列表找「可见候选容器」，把容器子树序列化成
  紧凑节点表（tag/class/自有文本/几何/可见/checked/disabled/白名单属性），并给每个节点打
  ``data-lumina-quiz-node="候选序号:节点序号"`` 标记；JS 里**没有**任何弹题语义（题型/选项/提交
  都在 Python 里判）；
* Python 侧的 :func:`parse_quiz_snapshot` 用一个极小的 CSS 子集（tag/.class/#id/[attr]/[attr*='v']
  + 后代与子代组合器）在快照树上跑**实测选择器**，解析出题/选项/提交/关闭；
* 这样「解析」这件事可以在 pytest 里用真机 ``quiz.html`` 做 fixture 直接断言（不启动浏览器），
  而 JS 侧只剩机械的「取可见候选 + 序列化」。

采集（首次命中自动落盘，供以后改选择器）：::

    _诊断/quiz-20261216-090147/
      quiz.html         弹层 outerHTML（去 script / 行内 on* 事件 / 本模块标记，截断 200k 字符）
      quiz.png          整页截图（截不到只记 warning，不让落盘失败）
      meta.json         命中选择器、题干/选项快照、候选选择器命中数、URL（脱敏）
      visible-text.txt  弹层可见文本（定选择器时最有用的一份证据）

模块边界：本模块只认「页面 + 弹题信息」，不认识课型/适配器。
``core.platform.adapters.wisdom`` 用 :data:`QUIZ_AI_CONTAINER_SELECTORS` 与 :func:`detect_quiz`
补弹题识别；``core.playback.lesson_runner`` 用 :func:`answer_quiz` / :func:`capture_quiz` 接线。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from core.diagnose.snapshot import redact_url, strip_scripts_from_html

__all__ = [
    "JUDGE_TEXTS",
    "QUIZ_AI_CONTAINER_SELECTORS",
    "QUIZ_CANDIDATE_SELECTORS",
    "QUIZ_CLICK_TIMEOUT_MS",
    "QUIZ_CLOSE_BOX_SELECTOR",
    "QUIZ_CLOSE_ICON_SELECTOR",
    "QUIZ_CLOSE_ROUNDS",
    "QUIZ_CLOSE_SELECTORS",
    "QUIZ_CLOSE_STEP_TIMEOUT_S",
    "QUIZ_CLOSE_STRATEGIES",
    "QUIZ_CLOSE_TIMEOUT_S",
    "QUIZ_CONTAINER_SELECTOR",
    "QUIZ_CONTAINER_SELECTORS",
    "QUIZ_DEFAULT_VIEWPORT",
    "QUIZ_DISMISS_TIMEOUT_S",
    "QUIZ_DUMP_DIRNAME",
    "QUIZ_HIT_TEST_JS",
    "QUIZ_MASK_CLICK_MARGIN_PX",
    "QUIZ_MEASURED_CONTAINER_SELECTOR",
    "QUIZ_POLL_S",
    "QUIZ_POST_SUBMIT_AUTO_DISMISS_S",
    "QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS",
    "QUIZ_PREFER_CLOSE_AI",
    "QUIZ_PREFER_CLOSE_NON_AI",
    "QUIZ_PROBE_JS",
    "QUIZ_PROBE_SPEC",
    "QUIZ_QUESTION_ITEM_SELECTORS",
    "QUIZ_READY_SELECTORS",
    "QUIZ_READY_WAIT_S",
    "QUIZ_RELAXED_SELECTORS",
    "QUIZ_REPROBE_ATTEMPTS",
    "QUIZ_STEM_SELECTORS",
    "QUIZ_SUBMIT_ATTEMPTS",
    "QUIZ_SUBMIT_DONE_TEXTS",
    "QUIZ_SUBMIT_SELECTORS",
    "QUIZ_SUBMIT_TEXTS",
    "QUIZ_TOPIC_TITLE_SELECTOR",
    "TRUE_TEXTS",
    "QuizDump",
    "QuizInfo",
    "QuizKind",
    "QuizOption",
    "QuizPage",
    "QuizQuestion",
    "QuizResult",
    "QuizStatus",
    "ReloadResumeFn",
    "SnapshotCandidate",
    "SnapshotNode",
    "answer_quiz",
    "capture_quiz",
    "container_content_counts",
    "count_quiz_selector_hits",
    "default_quiz_dump_root",
    "detect_quiz",
    "new_quiz_dump_dir",
    "node_selector",
    "parse_quiz_feedback",
    "parse_quiz_snapshot",
    "parse_snapshot",
    "query_snapshot",
    "select_rule_targets",
]

LOGGER = logging.getLogger(__name__)

#: 时间源：单调秒（测试注入虚拟时钟）。
ClockFn = Callable[[], float]
#: 等待函数（测试注入「立刻返回 + 快进虚拟时钟」的实现）。
SleepFn = Callable[[float], Awaitable[None]]
#: T21 关闭兜底：重载课程页 + 重新激活当前课时；返回 True = 重载并激活成功。
#: 由播放层（core.playback.lesson_runner）用适配器接线，quiz 模块不硬编码 wisdom。
ReloadResumeFn = Callable[[], Awaitable[bool]]


def _default_clock() -> float:
    return time.monotonic()


async def _default_sleep(delay: float) -> None:
    await asyncio.sleep(delay)


async def _maybe_await(value: object) -> object:
    """同步/异步返回值都接受（Playwright 全是 async，假页常是 sync）。"""
    if inspect.isawaitable(value):
        return await value
    return value


class _QuizCancelled(Exception):
    """弹题处理期间收到停止/暂停：立即中止整条作答链（R-03；不是作答失败）。"""


def _cancel_requested(should_cancel: Callable[[], bool] | None) -> bool:
    """查一次取消回调（未注入=False；回调抛异常按未取消继续，不能炸掉作答）。"""
    if should_cancel is None:
        return False
    try:
        return bool(should_cancel())
    except Exception as err:  # noqa: BLE001 - 控制回调的异常不能变成作答异常
        LOGGER.debug("should_cancel 回调抛异常（按未取消继续）：%s", err)
        return False


def _raise_if_cancelled(should_cancel: Callable[[], bool] | None) -> None:
    """命中控制回调就抛出内部取消异常（由 answer_quiz / detect_quiz 统一收口）。"""
    if _cancel_requested(should_cancel):
        raise _QuizCancelled

# ---------------------------------------------------------------------------
# 标记属性与实测选择器
#
# 约定：JS 探针在**每个**序列化节点上打 data-lumina-quiz-node="候选:节点" 标记，
# 容器根另外打 data-lumina-quiz="1"；点击/复核只用标记选择器定位（同一次快照内稳定）。
# ---------------------------------------------------------------------------

QUIZ_MARK_ATTRIBUTE: Final = "data-lumina-quiz"
QUIZ_NODE_ATTRIBUTE: Final = "data-lumina-quiz-node"
#: 探针标记后的容器选择器（等弹层消失时按它判「节点还在不在」）。
QUIZ_CONTAINER_SELECTOR: Final = f"[{QUIZ_MARK_ATTRIBUTE}='1']"

#: **实测**（2026-12-16 真机 quiz-20261216-090147）：AI 随堂练习的容器。
QUIZ_AI_CONTAINER_SELECTORS: Final[tuple[str, ...]] = (".ai-test-question-wrapper",)
#: 首选容器选择器（wisdom 的已知干扰层快路径也用它）。
QUIZ_MEASURED_CONTAINER_SELECTOR: Final = QUIZ_AI_CONTAINER_SELECTORS[0]

#: 标题（判断「是不是 AI 随堂练习」）。
QUIZ_TITLE_SELECTORS: Final[tuple[str, ...]] = (".header-box .tit", ".tit")
#: 题（一题一个 .ques .item；真机 1 题）。
QUIZ_QUESTION_ITEM_SELECTORS: Final[tuple[str, ...]] = (
    ".ques .item",
    ".ques-card-box",
    ".ques > .item",
)
#: 题干 / 题型前缀。
QUIZ_STEM_SELECTORS: Final[tuple[str, ...]] = (".question", ".row .question", ".stem")
QUIZ_TYPE_SELECTORS: Final[tuple[str, ...]] = (".type", ".row .type", ".question-type")
#: 选项（真机：.options .option；标签 .class-question-select + 文案 .answer）。
QUIZ_OPTION_SELECTORS: Final[tuple[str, ...]] = (".options .option", ".option", "[class*='option']")
QUIZ_OPTION_LABEL_SELECTORS: Final[tuple[str, ...]] = (".class-question-select",)
QUIZ_OPTION_TEXT_SELECTORS: Final[tuple[str, ...]] = (".answer",)
#: 提交按钮（真机 .submit-footer .submit-btn，文本「提交作答」；其余按文案兜底）。
QUIZ_SUBMIT_SELECTORS: Final[tuple[str, ...]] = (
    ".submit-footer .submit-btn",
    ".submit-btn",
    ".submits",
    "button",
    "[role='button']",
)
#: 关闭按钮（真机 .close-box 里的 svg.icon-close）。
#: 优先点 .close-box（平台的事件监听一般挂在这个 div 上，svg 可能 pointer-events:none，
#: 那样 elementFromPoint 会返回 .close-box 而不是 svg，命中测试会判「没点在目标上」）。
QUIZ_CLOSE_SELECTORS: Final[tuple[str, ...]] = (
    ".close-box",
    ".close-box svg.icon-close",
    "svg.icon-close",
    "[class*='close']",
)

#: spec 里唯一的弹题选择器（overlays.yaml QUESTION_STUDYWISDOM）：**真机 0 命中**
#: （2026-12-16 实测），只在「平台回滚到老结构」时有用；保留为兜底候选，不作主路径。
QUIZ_TOPIC_TITLE_SELECTOR: Final = ".topic-title"

#: 老结构候选（T17 遗留，按优先级排在实测容器之后；全部真机 0 命中过）。
QUIZ_CANDIDATE_SELECTORS: Final[tuple[str, ...]] = (
    QUIZ_TOPIC_TITLE_SELECTOR,
    ".question-title",
    ".subject-title",
    ".quiz-title",
    ".topic-item",
)

#: 通用弹层容器（aria-modal / Element UI 遮罩 / 通用 modal 类名）：
#: 命中后还要过 :func:`_looks_like_quiz`，否则学前必读之类的提醒弹窗会被误判成弹题。
QUIZ_CONTAINER_SELECTORS: Final[tuple[str, ...]] = (
    ".el-overlay-dialog .el-dialog",
    "[aria-modal='true']",
    "[role='dialog']",
    ".el-message-box",
    ".el-dialog",
    "[class*='modal']",
    "[class*='dialog']",
    "[class*='popup']",
)

#: 放宽匹配：class 里带这些关键字的元素也算候选（真机 class 名未知时的兜底主力）。
QUIZ_RELAXED_SELECTORS: Final[tuple[str, ...]] = (
    "[class*='quiz']",
    "[class*='question']",
    "[class*='topic']",
    "[class*='answer']",
    "[class*='subject']",
    "[class*='exam']",
    "[class*='exercise']",
)

#: 提交按钮文本（按文案匹配，不依赖 class；顺序 = 精确度）。
QUIZ_SUBMIT_TEXTS: Final[tuple[str, ...]] = (
    "提交作答",
    "提交答案",
    "提交",
    "确定",
    "交卷",
    "保存",
)

#: 判「这可能是一道题」的提示词（只用于减少快照候选数量 + 兜底判弹题）。
QUIZ_HINT_WORDS: Final[tuple[str, ...]] = (
    "作答",
    "答案",
    "题干",
    "题",
    "判断",
    "选项",
    "正确",
    "错误",
)

#: 判断题的「对/错」类文案（判题型用）。
JUDGE_TEXTS: Final[tuple[str, ...]] = (
    "正确",
    "错误",
    "对",
    "错",
    "√",
    "×",
    "✓",
    "✗",
    "true",
    "false",
    "是",
    "否",
)

#: 规则作答时视为「正确」的选项文案（与 JUDGE_TEXTS 分开：这里只挑对的）。
TRUE_TEXTS: Final[tuple[str, ...]] = (
    "正确",
    "对",
    "√",
    "✓",
    "是",
    "true",
    "yes",
)

#: 采集时要统计命中数的选择器（实测 + 候选 + 放宽 + 容器 + 常见表单元件）。
QUIZ_DIAGNOSTIC_SELECTORS: Final[tuple[str, ...]] = (
    *QUIZ_AI_CONTAINER_SELECTORS,
    QUIZ_TOPIC_TITLE_SELECTOR,
    *QUIZ_QUESTION_ITEM_SELECTORS,
    *QUIZ_STEM_SELECTORS,
    *QUIZ_OPTION_SELECTORS,
    *QUIZ_SUBMIT_SELECTORS,
    *QUIZ_CLOSE_SELECTORS,
    *QUIZ_CANDIDATE_SELECTORS,
    *QUIZ_RELAXED_SELECTORS,
    *QUIZ_CONTAINER_SELECTORS,
    "input[type='radio']",
    "input[type='checkbox']",
    ".el-radio",
    ".el-checkbox",
    "[class*='option']",
    "button",
)

#: 等弹层消失的上限（秒，需求 D3；上游这里是无限等待）。
QUIZ_DISMISS_TIMEOUT_S: Final = 10.0
#: 点关闭后等弹层消失的上限（秒；关闭比提交快，不用等满 10s）。
QUIZ_CLOSE_TIMEOUT_S: Final = 5.0
#: 轮询间隔（秒）。
QUIZ_POLL_S: Final = 0.5
#: 单次真实鼠标点击的上限（毫秒，D3：所有交互都要显式上限）。
QUIZ_CLICK_TIMEOUT_MS: Final = 3_000
#: 没有提交按钮时，等「平台自己收题」的上限（秒，避免白等满 10s）。
QUIZ_AUTOSUBMIT_WAIT_S: Final = 2.0
#: 单个选项的点选重试次数（T24：只用于「句柄失效」这类点击没发出去的重探，不再用于
#: 「复核 selected 态」——选中态读不到不算失败；保留常量避免破坏外部 import）。
QUIZ_CLICK_ATTEMPTS: Final = 2
#: T24 提交次数上限：首次提交 + 弹层没消失后重新探测重试 1 次。
#: T26 收窄：只有「提交按钮仍是『提交作答』可点」才走这个重试（按钮已「已提交」时重试是无效点击）。
QUIZ_SUBMIT_ATTEMPTS: Final = 2

# T26 提交后三段式（真机 2026-12-16 13:50：答错留在反馈页、答对自动关）：

#: 提交后等「平台自己关弹层」的上限（秒）。真机答对时平台会自己关（6.6s 内完成整节），
#: 答错时**根本不会关**——只等 4s 就去读提交按钮状态 + 点 ×，别白等 10s。
QUIZ_POST_SUBMIT_AUTO_DISMISS_S: Final = 4.0
#: 提交后留在反馈页时真实鼠标点关闭的尝试次数（首次 + 重试 1 次）。
QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS: Final = 2
#: 提交按钮「平台已收下答案」的文本（真机答错后从「提交作答」变成「已提交」且被禁用）。
QUIZ_SUBMIT_DONE_TEXTS: Final = ("已提交",)

# T23 真机（2026-12-16 12:10，_诊断/run-20261216-120300）：AI 随堂练习的 4 种关闭策略 × 2 轮
# 共 8 次点击**全部无效**，而且点击过程触发平台重绘，把选项节点换掉（之后点选报「已不在 DOM
# 上」）。平台本意就是「提交作答」后自己关弹层 —— 所以 AI 练习**不再尝试关闭**，直接作答。

#: T23：AI 随堂练习是否仍然尝试关闭。**恒为 False**：关闭在这个平台没有成功证据，且会触发
#: 平台重绘、把可作答的选项句柄捣碎（保留常量只为不破坏外部 import / 紧急时可切回旧路径）。
QUIZ_PREFER_CLOSE_AI: Final = False

#: 非 AI 练习的普通弹题是否优先尝试关闭（T21 的四级策略保留在这里；可被 answer_quiz 参数覆盖）。
#: 默认 **False**（T23 口径：两种弹题都默认直接作答）——真机实测这个平台的关闭入口全部无效
#: （4 策略 × 2 轮 8 次点击弹层仍在），而且关闭计分题可能被平台记成未完成；需求基线 D08 也写明
#: 「弹题自动作答默认开启」。四级关闭策略保留实现，传 ``prefer_close_non_ai=True`` 才启用。
QUIZ_PREFER_CLOSE_NON_AI: Final = False

#: 平台重绘恢复：点选/提交前「重新探测 + 取最新句柄」的最多次数。
#: 真机证据（2026-12-16 12:10）：点击关闭按钮触发重绘后，旧节点标记全部失效，必须重新探测。
QUIZ_REPROBE_ATTEMPTS: Final = 3

# T21 关闭策略（真机 2026-12-16 10:09：点 .close-box 后 5s 弹层没消失，必须逐级升级）：

#: 关闭策略的总轮数（一轮 = 四级策略各试一次；真机第一轮可能被内容未就绪拖住）。
QUIZ_CLOSE_ROUNDS: Final = 2
#: 单个关闭策略动作后确认弹层消失的上限（秒；比整轮 close_timeout 短）。
QUIZ_CLOSE_STEP_TIMEOUT_S: Final = 2.0
#: 关闭策略（顺序即优先级；全部用真实鼠标 / 真实按键，禁止 DOM 合成点击）。
QUIZ_CLOSE_STRATEGIES: Final[tuple[str, ...]] = (
    "close-box",
    "close-icon",
    "escape",
    "mask",
)
#: 真机实测的关闭按钮（T21 按几何中心点它）。
QUIZ_CLOSE_BOX_SELECTOR: Final = ".close-box"
QUIZ_CLOSE_ICON_SELECTOR: Final = "svg.icon-close"
#: 点容器外遮罩时的视口边距（像素）：贴边点，避开弹层矩形。
QUIZ_MASK_CLICK_MARGIN_PX: Final = 2.0
#: 读不到页面视口时的兜底尺寸（与 wisdom 的默认口径一致）。
QUIZ_DEFAULT_VIEWPORT: Final[tuple[float, float]] = (1440.0, 900.0)

# T21 内容就绪（题目异步加载）：

#: 内容就绪判据（**容器内部**查询；任一 > 0 即就绪）。
QUIZ_READY_SELECTORS: Final[tuple[str, ...]] = (".ques .item", ".options .option")
#: 等内容就绪的上限（秒；真机题目异步加载。PlaybackConfig.quiz_ready_wait_s 可配）。
QUIZ_READY_WAIT_S: Final = 8.0

#: 采集产物：仓库根下的 _诊断 目录（与 tools/* 的 --out 默认值同源）。
QUIZ_DUMP_DIRNAME: Final = "_诊断"
REPO_ROOT: Final = Path(__file__).resolve().parents[2]
#: 采集产物 schema（meta.json 的判别字段，方便以后脚本按版本解析；/2 起带 content_ready）。
QUIZ_SCHEMA: Final = "lumina.quiz/2"
#: 快照 schema（探针返回值版本；改字段时一起改）。
QUIZ_SNAPSHOT_SCHEMA: Final = "lumina.quiz-snapshot/2"
#: 落盘 HTML 截断长度（真机整页 5.7MB，弹层片段一般几十 KB，留足余量）。
QUIZ_DUMP_HTML_LIMIT: Final = 200_000
#: 可见文本截断长度。
QUIZ_DUMP_TEXT_LIMIT: Final = 8_000

#: 选项文案前缀（A. / A、 / 1、 / (1) 之类），判题型 / 挑「正确」前先剥掉。
_OPTION_LABEL_PREFIX_RE: Final = re.compile(r"^\s*(?:[A-Za-z]|\d{1,2}|[ivx]{1,4})\s*[.、．:：)）]\s*")
#: 去掉探针打的标记属性（采集落盘时用，避免下次看 dump 误以为平台 DOM 自带这些标记）。
_LUMINA_MARK_ATTR_RE: Final = re.compile(
    r'\s(?:data-lumina-quiz|data-lumina-quiz-node)="[^"]*"'
)
# ---------------------------------------------------------------------------
# 探针脚本：只做「取可见候选容器 + 序列化子树 + 打标记」，不含弹题语义
#
# 为什么拆成「JS 快照 + Python 解析」：真机 DOM 千变万化，弹题语义（题/选项/提交/关闭）
# 放在 Python 里才能用真机 quiz.html 做 fixture 在 pytest 里直接断言；JS 侧只保留机械的
# 可见性判断（getComputedStyle / getBoundingClientRect）与 DOM 序列化——这些在单测里由假页
# 顶替，真机行为仍需要跑一次课确认（见任务回报的「仍需真机验证」）。
# ---------------------------------------------------------------------------

#: 返回 ``{schema, found, viewport, candidates: [{matched_selector, evidence, root, nodes,
#: visible_text, html}]}``；``found=false`` 表示页面上没有可见候选弹层。
#: 入参是一个 spec（见 :data:`QUIZ_PROBE_SPEC`）。
QUIZ_PROBE_JS: Final = r"""

(spec) => {
  const CONTAINER_MARK = spec.container_mark;
  const NODE_MARK = spec.node_mark;
  const MARK_ATTRS = spec.attr_names;
  const LIMITS = spec.limits;
  const clean = (value) => String(value === undefined || value === null ? '' : value)
    .replace(/\s+/g, ' ')
    .trim();
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1 || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (!style) return false;
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    if (Number(style.opacity || '1') < 0.05) return false;
    const box = el.getBoundingClientRect();
    if (box.width < 2 || box.height < 2) return false;
    return box.bottom > 0 && box.top < window.innerHeight
      && box.right > 0 && box.left < window.innerWidth;
  };
  const ownText = (el) => {
    let out = '';
    for (const child of el.childNodes) {
      if (child.nodeType === 3) out += child.nodeValue === undefined ? '' : child.nodeValue;
    }
    return clean(out);
  };
  const subtreeText = (el) => clean(el.innerText === undefined ? el.textContent : el.innerText);
  const classTokens = (el) => Array.from(el.classList || []).slice(0, 16);
  const attrsOf = (el) => {
    const out = {};
    for (const name of MARK_ATTRS) {
      if (el.hasAttribute(name)) out[name] = String(el.getAttribute(name));
    }
    return out;
  };
  const rectOf = (el) => {
    const box = el.getBoundingClientRect();
    return {
      x: Number(box.x.toFixed(1)),
      y: Number(box.y.toFixed(1)),
      width: Number(box.width.toFixed(1)),
      height: Number(box.height.toFixed(1)),
    };
  };
  const checkedOf = (el) => (el.checked === true)
    || el.getAttribute('aria-checked') === 'true'
    || el.getAttribute('aria-selected') === 'true';
  const disabledOf = (el) => (el.disabled === true)
    || el.getAttribute('aria-disabled') === 'true';

  document.querySelectorAll('[' + NODE_MARK + ']').forEach((el) => el.removeAttribute(NODE_MARK));
  document.querySelectorAll('[' + CONTAINER_MARK + ']').forEach((el) => el.removeAttribute(CONTAINER_MARK));

  const lookup = (selectors, evidence, limit) => {
    const picks = [];
    for (const selector of selectors) {
      let nodes = [];
      try { nodes = Array.from(document.querySelectorAll(selector)); } catch (err) { nodes = []; }
      for (const node of nodes.slice(0, limit)) {
        if (!isVisible(node)) continue;
        picks.push({ el: node, selector: selector, evidence: evidence });
        if (picks.length >= limit) return picks;
      }
    }
    return picks;
  };
  // 只用于「少抓几个候选」的粗筛（不决定是否弹题；最终判题在 Python 里，可单测）。
  const looksQuizish = (el) => {
    const optionish = el.querySelectorAll(
      "[class*='option'], [class*='answer'], [class*='topic-item'], input[type='radio'], input[type='checkbox']",
    ).length;
    if (optionish >= 2) return true;
    const hinted = spec.hint_words.some((word) => subtreeText(el).indexOf(word) >= 0);
    if (!hinted) return false;
    return el.querySelector("button, [role='button'], [class*='submit'], [class*='btn']") !== null;
  };

  let picks = lookup(spec.measured_containers, 'measured-container', LIMITS.max_candidates);
  if (picks.length === 0) {
    const raw = [];
    for (const group of [
      [spec.candidates, 'candidate-selector'],
      [spec.relaxed, 'relaxed-keyword'],
      [spec.containers, 'modal-container'],
    ]) {
      for (const pick of lookup(group[0], group[1], LIMITS.max_candidates)) raw.push(pick);
    }
    const kept = [];
    for (const pick of raw) {
      if (kept.some((other) => other.el === pick.el || other.el.contains(pick.el))) continue;
      if (!looksQuizish(pick.el)) continue;
      kept.push(pick);
      if (kept.length >= LIMITS.max_candidates) break;
    }
    picks = kept;
  }
  if (picks.length === 0) {
    return { schema: spec.schema, found: false };
  }

  const budget = { nodes: LIMITS.max_total_nodes };
  const candidates = [];
  picks.forEach((pick, candIndex) => {
    if (budget.nodes <= 0) return;
    const elements = [];
    const nodes = [];
    const walk = (el, parentId, depth) => {
      if (budget.nodes <= 0 || nodes.length >= LIMITS.max_nodes_per_candidate) return;
      const id = nodes.length;
      elements.push(el);
      nodes.push({
        id: id,
        parent: parentId,
        tag: String(el.tagName || '').toLowerCase(),
        cls: classTokens(el),
        text: ownText(el).slice(0, 300),
        rect: rectOf(el),
        visible: isVisible(el),
        checked: checkedOf(el),
        disabled: disabledOf(el),
        attrs: attrsOf(el),
      });
      budget.nodes -= 1;
      if (depth >= LIMITS.max_depth) return;
      for (const child of el.children) walk(child, id, depth + 1);
    };
    walk(pick.el, -1, 0);
    if (nodes.length === 0) return;
    pick.el.setAttribute(CONTAINER_MARK, '1');
    nodes.forEach((node) => {
      elements[node.id].setAttribute(NODE_MARK, candIndex + ':' + node.id);
    });
    candidates.push({
      matched_selector: pick.selector,
      evidence: pick.evidence,
      root: 0,
      nodes: nodes,
      visible_text: subtreeText(pick.el).slice(0, 8000),
      html: String(pick.el.outerHTML || '').slice(0, LIMITS.max_html),
    });
  });
  if (candidates.length === 0) {
    return { schema: spec.schema, found: false };
  }
  return {
    schema: spec.schema,
    found: true,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    candidates: candidates,
  };
}

"""

#: 命中测试：这个坐标最上层是谁、是否落在目标节点（或其子节点）里。
#: 入参 ``[x, y, 标记选择器]``；返回 ``{target, inside, tag, cls}``。
QUIZ_HIT_TEST_JS: Final = r"""

([x, y, selector]) => {
  const describe = (el) => (el
    ? { tag: String(el.tagName || '').toLowerCase(), cls: String(el.getAttribute('class') || '') }
    : { tag: null, cls: '' });
  let target = null;
  try { target = document.querySelector(selector); } catch (err) { target = null; }
  const el = document.elementFromPoint(x, y);
  if (!target) {
    return Object.assign({ target: false, inside: false }, describe(el));
  }
  if (!el) {
    return Object.assign({ target: true, inside: false }, describe(null));
  }
  return Object.assign(
    { target: true, inside: el === target || target.contains(el) },
    describe(el),
  );
}

"""

#: 没有弹层时兜底取整页可见文本（采集用；页面可能已经变了）。
QUIZ_BODY_TEXT_JS: Final = r"""
() => {
  if (!document.body) return '';
  return String(document.body.innerText || '').slice(0, 8000);
}
"""

#: 探针入参：选择器/文案/上限全部从这里来（别在 JS 里硬编码 class，改选择器只改 Python 常量）。
QUIZ_PROBE_SPEC: Final[Mapping[str, object]] = {
    "schema": QUIZ_SNAPSHOT_SCHEMA,
    "container_mark": QUIZ_MARK_ATTRIBUTE,
    "node_mark": QUIZ_NODE_ATTRIBUTE,
    "attr_names": [
        "role",
        "aria-modal",
        "aria-checked",
        "aria-selected",
        "aria-disabled",
        "aria-label",
        "type",
        "id",
        "name",
        "title",
    ],
    "measured_containers": list(QUIZ_AI_CONTAINER_SELECTORS),
    "candidates": list(QUIZ_CANDIDATE_SELECTORS),
    "relaxed": list(QUIZ_RELAXED_SELECTORS),
    "containers": list(QUIZ_CONTAINER_SELECTORS),
    "hint_words": list(QUIZ_HINT_WORDS),
    "limits": {
        "max_candidates": 4,
        "max_nodes_per_candidate": 500,
        "max_total_nodes": 900,
        "max_depth": 24,
        "max_html": QUIZ_DUMP_HTML_LIMIT,
    },
}

# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


class QuizKind(StrEnum):
    """题型（决定规则作答策略：单选点第一个 / 多选全选 / 判断题选「正确」）。"""

    SINGLE = "single"
    MULTIPLE = "multiple"
    JUDGE = "judge"
    #: 结构认不出来（没有 input、文案也不像判断题）：只敢在有提交按钮时点第一个。
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class SnapshotNode:
    """快照里的一个 DOM 节点（JS 序列化的最小信息集）。"""

    id: int
    parent: int = -1
    tag: str = ""
    cls: tuple[str, ...] = ()
    text: str = ""
    rect: tuple[float, float, float, float] | None = None
    visible: bool = True
    checked: bool = False
    disabled: bool = False
    attrs: tuple[tuple[str, str], ...] = ()

    @property
    def class_attr(self) -> str:
        """class 属性的字符串形态（匹配 ``[class*='...']`` 用）。"""
        return " ".join(self.cls)

    @property
    def attr_map(self) -> dict[str, str]:
        """白名单属性转 dict（每次访问重建；节点数很少，不值得缓存）。"""
        return dict(self.attrs)


@dataclass(frozen=True, slots=True)
class SnapshotCandidate:
    """一个候选弹层容器（根 + 子树节点表 + JS 侧的可见文本/outerHTML）。"""

    index: int = 0
    matched_selector: str = ""
    evidence: str = ""
    root: int = 0
    nodes: tuple[SnapshotNode, ...] = ()
    visible_text: str = ""
    html: str = ""

    @property
    def root_node(self) -> SnapshotNode | None:
        """容器根节点。"""
        return next((node for node in self.nodes if node.id == self.root), None)

    @property
    def container_class(self) -> str:
        """容器根的 class（日志/overlay handle 用）。"""
        root = self.root_node
        return root.class_attr if root is not None else ""


@dataclass(frozen=True, slots=True)
class QuizOption:
    """一个可点选项（node 是快照节点号，点选时用它定位）。"""

    index: int
    text: str
    checked: bool = False
    disabled: bool = False
    question: int = 0
    node: int | None = None
    rect: tuple[float, float, float, float] | None = None
    cls: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class QuizQuestion:
    """一道题（题干 + 题型前缀 + 选项）。"""

    index: int
    stem: str = ""
    type_prefix: str = ""
    options: tuple[QuizOption, ...] = ()


@dataclass(frozen=True, slots=True)
class QuizInfo:
    """一次弹题探测的快照（题/选项/提交/关闭/AI 练习标记/命中证据）。"""

    kind: QuizKind = QuizKind.UNKNOWN
    #: 扁平选项（跨题按出现顺序编号；上层日志/兼容用）。
    options: tuple[QuizOption, ...] = ()
    #: 逐题结构（真机 1 题；多题时一题一条）。
    questions: tuple[QuizQuestion, ...] = ()
    question: str | None = None
    type_prefix: str = ""
    matched_selector: str | None = None
    evidence: str = ""
    has_submit: bool = False
    submit_text: str | None = None
    has_close: bool = False
    is_ai_practice: bool = False
    ai_title: str | None = None
    candidate_index: int | None = None
    container_node: int | None = None
    submit_node: int | None = None
    submit_rect: tuple[float, float, float, float] | None = None
    #: T26 提交按钮是否已是禁用态（disabled / aria-disabled / class 含 disabled）：
    #: 提交后按钮变「已提交」+ 禁用 = 平台已收下答案，再点没有意义，只能点 × 关反馈页。
    submit_disabled: bool = False
    close_node: int | None = None
    close_rect: tuple[float, float, float, float] | None = None
    #: T21 关闭按钮图标的几何（``svg.icon-close``，第二级关闭策略用）。
    close_icon_rect: tuple[float, float, float, float] | None = None
    #: 容器根的几何（点容器外遮罩时要避开它）。
    container_rect: tuple[float, float, float, float] | None = None
    #: T21 内容是否就绪（**容器内部** ``.ques .item`` / ``.options .option`` > 0）。
    content_ready: bool = False
    #: 容器内部计数（-1 = 读不到；严格限定容器，不是整页命中数）。
    container_item_count: int = -1
    container_option_count: int = -1
    container_selector: str = QUIZ_CONTAINER_SELECTOR
    container_class: str = ""
    container_html: str = ""
    visible_text: str = ""
    #: T26 平台判题反馈（提交后留在反馈页才有；真机答错：「回答错误 正确答案: C」）。
    feedback_text: str = ""
    #: T26 反馈里的正确答案（如 ``C`` / ``对``）；没有「正确答案」时 None。
    correct_answer: str | None = None

    @property
    def has_options(self) -> bool:
        """是否解析到了可点选项（False = 只能转人工）。"""
        return bool(self.options)

    @property
    def option_texts(self) -> tuple[str, ...]:
        """全部选项文案（日志/指纹用）。"""
        return tuple(option.text for option in self.options)

    @property
    def signature(self) -> str:
        """题目指纹（题型 + 题干 + 选项）：上层可据此做「同一题不重复点」去重。"""
        return "|".join((self.kind.value, self.question or "", *self.option_texts))


class QuizStatus(StrEnum):
    """一次作答的结论（每个非 ok 都是「要人工」的细分原因）。"""

    ANSWERED = "answered"
    #: T26 已作答并提交（平台已收下答案），平台留在反馈页时显式点右上角 × 关闭成功。
    ANSWERED_WITH_CLOSE = "answered_with_close"
    #: AI 随堂练习已按策略关闭（不影响成绩，不是「作答」）。
    DISMISSED = "dismissed"
    #: AI 随堂练习关闭全失败 → 重载课程页 + 重新激活课时续播，重载后弹层已消失（T21）。
    RELOAD_RESUMED = "reload_resumed"
    #: 解析不到选项 / 策略不可用 / 结构不可信：直接交人工，不再尝试。
    NEED_HUMAN = "need_human"
    #: 真实鼠标点击的坐标被别的元素挡住（遮罩/浮层），点下去只会点到遮罩上。
    CLICK_BLOCKED = "click_blocked"
    #: 真实鼠标点击本身失败（没有 mouse 能力 / 点击抛错 / 超时）。
    #: T24：**选中态读不到不再算失败**（平台用样式/伪元素表达选中，class 不变）。
    CLICK_FAILED = "click_failed"
    #: 快照句柄失效（节点已不在 DOM 上），重新探测也拿不到可用句柄（T23：STALE）。
    STALE = "stale"
    #: 重新探测到弹层还在，但结构已被平台重绘（选项全没了 / 对不上），不再闷头点旧节点（T23）。
    REDRAWN = "redrawn"
    #: 找不到提交按钮，或点了提交但失败。
    SUBMIT_FAILED = "submit_failed"
    #: 已作答并提交，但弹层在上限内没有消失（提交可能被校验拦下）。
    NOT_DISMISSED = "not_dismissed"
    #: 作答过程中的未分类异常（不抛给播放循环）。
    ERROR = "error"
    #: R-03：弹题处理期间收到停止 / 暂停（should_cancel 命中）→ 立即中止；不是作答失败，
    #: 不发 rule_answer_failed、不归档、不转人工，由播放循环按控制中止优雅收尾。
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class QuizResult:
    """一次作答的结论（不抛异常，reason 一定是人话）。"""

    status: QuizStatus
    reason: str
    quiz: QuizInfo | None = None
    selected: tuple[int, ...] = ()
    elapsed_s: float = 0.0
    dump_dir: Path | None = None

    @property
    def ok(self) -> bool:
        """是否已自动处理成功（作答成功 / 按策略关闭 / 重载续播）。"""
        return self.status in (
            QuizStatus.ANSWERED,
            QuizStatus.ANSWERED_WITH_CLOSE,
            QuizStatus.DISMISSED,
            QuizStatus.RELOAD_RESUMED,
        )

    @property
    def dismissed(self) -> bool:
        """是否是「关闭 AI 随堂练习」这条成功路径。"""
        return self.status is QuizStatus.DISMISSED

    @property
    def closed_after_answer(self) -> bool:
        """是否是「提交后留在反馈页 → 显式点关闭」这条成功路径（T26）。"""
        return self.status is QuizStatus.ANSWERED_WITH_CLOSE

    @property
    def reloaded(self) -> bool:
        """是否是「关闭全失败 → 重载续播」这条兜底成功路径（T21）。"""
        return self.status is QuizStatus.RELOAD_RESUMED

    @property
    def needs_human(self) -> bool:
        """是否要转人工（非成功即人工，不再细分给上层）。"""
        return not self.ok


@dataclass(frozen=True, slots=True)
class QuizDump:
    """一次弹题 DOM 采集的产物路径与 meta（供日志与「把目录发回来」）。"""

    out_dir: Path
    html_path: Path
    screenshot_path: Path | None
    meta_path: Path
    visible_text_path: Path
    selector_hits: dict[str, int] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

# ---------------------------------------------------------------------------
# 纯函数层 1：快照解析 + 极小 CSS 子集查询（单测直接喂真机 quiz.html 的快照）
# ---------------------------------------------------------------------------


def _collapse_text(raw: object) -> str | None:
    """压空白去首尾；空串按「读不到」处理（返回 None，不返回空串）。"""
    if raw is None:
        return None
    text = " ".join(str(raw).split())
    return text or None


def _parse_rect(raw: object) -> tuple[float, float, float, float] | None:
    """``{x, y, width, height}`` → ``(x, y, width, height)``；坏值返回 None。"""
    if not isinstance(raw, Mapping):
        return None
    try:
        return (
            float(raw["x"]),  # type: ignore[arg-type]
            float(raw["y"]),  # type: ignore[arg-type]
            float(raw["width"]),  # type: ignore[arg-type]
            float(raw["height"]),  # type: ignore[arg-type]
        )
    except (KeyError, TypeError, ValueError):
        return None


def _parse_attrs(raw: object) -> tuple[tuple[str, str], ...]:
    """白名单属性 ``{name: value}`` → 有序元组；坏值丢字段。"""
    if not isinstance(raw, Mapping):
        return ()
    pairs = []
    for name, value in raw.items():
        if isinstance(name, str) and value is not None:
            pairs.append((name, str(value)))
    return tuple(pairs)


def _parse_nodes(raw: object) -> tuple[SnapshotNode, ...]:
    """把 JS 的 nodes 数组解析成 :class:`SnapshotNode`；单个坏节点只丢自己。"""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    nodes: list[SnapshotNode] = []
    for position, item in enumerate(raw):
        if not isinstance(item, Mapping):
            continue
        node_id = item.get("id")
        if not isinstance(node_id, int) or isinstance(node_id, bool) or node_id < 0:
            node_id = position
        parent = item.get("parent")
        cls_raw = item.get("cls")
        cls: tuple[str, ...] = ()
        if isinstance(cls_raw, Sequence) and not isinstance(cls_raw, (str, bytes)):
            cls = tuple(str(token) for token in cls_raw if str(token))
        nodes.append(
            SnapshotNode(
                id=node_id,
                parent=parent if isinstance(parent, int) and not isinstance(parent, bool) else -1,
                tag=str(item.get("tag") or "").lower(),
                cls=cls,
                text=str(item.get("text") or ""),
                rect=_parse_rect(item.get("rect")),
                visible=bool(item.get("visible", True)),
                checked=bool(item.get("checked")),
                disabled=bool(item.get("disabled")),
                attrs=_parse_attrs(item.get("attrs")),
            )
        )
    return tuple(nodes)


def parse_snapshot(raw: object) -> tuple[SnapshotCandidate, ...]:
    """把探针返回值解析成候选容器列表；``found`` 不是真值 / 结构坏了返回空元组。

    容错口径：单个候选坏了只丢它，不影响其它候选（宁可少认一个弹层，也不让整次探测抛错）。
    """
    if not isinstance(raw, Mapping) or not raw.get("found"):
        return ()
    raw_candidates = raw.get("candidates")
    if not isinstance(raw_candidates, Sequence) or isinstance(raw_candidates, (str, bytes)):
        return ()
    candidates: list[SnapshotCandidate] = []
    for position, item in enumerate(raw_candidates):
        if not isinstance(item, Mapping):
            continue
        nodes = _parse_nodes(item.get("nodes"))
        if not nodes:
            continue
        root = item.get("root")
        candidates.append(
            SnapshotCandidate(
                index=position,
                matched_selector=_collapse_text(item.get("matched_selector")) or "",
                evidence=_collapse_text(item.get("evidence")) or "",
                root=root if isinstance(root, int) and not isinstance(root, bool) else 0,
                nodes=nodes,
                visible_text=str(item.get("visible_text") or ""),
                html=str(item.get("html") or ""),
            )
        )
    return tuple(candidates)

#: 极小 CSS 子集：``tag`` / ``.class`` / ``#id`` / ``[attr]`` / ``[attr='v']`` /
#: ``[attr*='v']`` / ``[attr^='v']`` / 后代组合器（空格）/ 子代组合器（``>``）。
#: 只支持本模块常量里用到的形态；不认识的形态返回「0 命中」（不抛错），
#: 避免一个怪选择器把整次弹题探测拖垮。
_COMPOUND_TOKEN_RE: Final = re.compile(r"([a-zA-Z][\w-]*)|#([\w-]+)|\.([\w-]+)|\[([^\]]*)\]")
_ATTR_SPEC_RE: Final = re.compile(r"^([\w-]+)(?:([*^$|~]?=)[\"']?(.*?)[\"']?)?$")


@dataclass(frozen=True, slots=True)
class _SelectorStep:
    """选择器的一个复合步骤（如 ``div.options`` / ``[class*='option']``）。"""

    tag: str | None = None
    node_id: str | None = None
    classes: tuple[str, ...] = ()
    attrs: tuple[tuple[str, str | None, str | None], ...] = ()


def _parse_selector_step(part: str) -> _SelectorStep | None:
    """解析一个复合步骤；含不支持语法（伪类/兄弟组合器等）时返回 None。"""
    tag: str | None = None
    node_id: str | None = None
    classes: list[str] = []
    attrs: list[tuple[str, str | None, str | None]] = []
    position = 0
    for match in _COMPOUND_TOKEN_RE.finditer(part):
        if match.start() != position:
            return None
        position = match.end()
        if match.group(1):
            tag = match.group(1).lower()
        elif match.group(2):
            node_id = match.group(2)
        elif match.group(3):
            classes.append(match.group(3))
        else:
            spec = _ATTR_SPEC_RE.match((match.group(4) or "").strip())
            if spec is None:
                return None
            attrs.append((spec.group(1), spec.group(2), spec.group(3)))
    if position != len(part):
        return None
    return _SelectorStep(
        tag=tag, node_id=node_id, classes=tuple(classes), attrs=tuple(attrs)
    )


def _parse_selector(
    selector: str,
) -> tuple[tuple[_SelectorStep, ...], tuple[bool, ...]] | None:
    """解析整条选择器 → ``(步骤, 是否子代组合器)``；不支持时返回 None。"""
    tokens = (selector or "").replace(">", " > ").split()
    steps: list[_SelectorStep] = []
    child_flags: list[bool] = []
    expect_child = False
    for token in tokens:
        if token == ">":
            if not steps or expect_child:
                return None
            expect_child = True
            continue
        step = _parse_selector_step(token)
        if step is None:
            return None
        steps.append(step)
        child_flags.append(expect_child)
        expect_child = False
    if not steps or expect_child:
        return None
    return tuple(steps), tuple(child_flags)


def _attr_value(node: SnapshotNode, name: str) -> str | None:
    """取节点属性值（class 特判成 token 拼接；id/role 等从白名单属性里取）。"""
    if name == "class":
        return node.class_attr
    return node.attr_map.get(name)


def _attr_matches(actual: str | None, operator: str | None, value: str | None) -> bool:
    """属性匹配：``=`` / ``*=`` / ``^=`` / ``$=`` / ``~=`` / ``|=``。"""
    if actual is None:
        return False
    if operator is None or value is None:
        return True
    if operator == "=":
        return actual == value
    if operator == "*=":
        return value in actual
    if operator == "^=":
        return actual.startswith(value)
    if operator == "$=":
        return actual.endswith(value)
    if operator == "~=":
        return value in actual.split()
    if operator == "|=":
        return actual == value or actual.startswith(value + "-")
    return False


def _step_matches(node: SnapshotNode | None, step: _SelectorStep) -> bool:
    """单个复合步骤是否命中节点。"""
    if node is None:
        return False
    if step.tag is not None and node.tag != step.tag:
        return False
    if step.node_id is not None and node.attr_map.get("id") != step.node_id:
        return False
    for token in step.classes:
        if token not in node.cls:
            return False
    for name, operator, value in step.attrs:
        if operator is None and value is None:
            if name == "class":
                if not node.cls:
                    return False
            elif name not in node.attr_map:
                return False
            continue
        if not _attr_matches(_attr_value(node, name), operator, value):
            return False
    return True


class _Tree:
    """一次候选快照的树视图：节点索引 + 子树文本 + CSS 子集查询。"""

    __slots__ = ("_nodes", "_children")

    def __init__(self, candidate: SnapshotCandidate) -> None:
        self._nodes = {node.id: node for node in candidate.nodes}
        children: dict[int, list[int]] = {node.id: [] for node in candidate.nodes}
        for node in candidate.nodes:
            if node.parent != node.id and node.parent in children:
                children[node.parent].append(node.id)
        self._children = {node_id: tuple(ids) for node_id, ids in children.items()}

    def node(self, node_id: int) -> SnapshotNode | None:
        """按节点号取节点。"""
        return self._nodes.get(node_id)

    def ids(self) -> tuple[int, ...]:
        """全部节点号（快照顺序 = 文档先序）。"""
        return tuple(self._nodes)

    def parent(self, node_id: int) -> int:
        """父节点号（根返回 -1）。"""
        node = self._nodes.get(node_id)
        return node.parent if node is not None else -1

    def children(self, node_id: int) -> tuple[int, ...]:
        """直接子节点。"""
        return self._children.get(node_id, ())

    def descendants(self, node_id: int) -> tuple[int, ...]:
        """后代节点（先序，含自身）。"""
        out: list[int] = []
        stack = [node_id]
        while stack:
            current = stack.pop()
            if current not in self._nodes:
                continue
            out.append(current)
            stack.extend(reversed(self._children.get(current, ())))
        return tuple(out)

    def is_descendant(self, node_id: int, ancestor: int) -> bool:
        """node_id 是否在 ancestor 的子树里（含自身）。"""
        current = node_id
        seen = 0
        while current >= 0 and seen <= len(self._nodes):
            if current == ancestor:
                return True
            current = self.parent(current)
            seen += 1
        return False

    def subtree_text(self, node_id: int) -> str:
        """子树可见文本（自有文本 + 后代文本，按文档顺序拼）。"""
        parts: list[str] = []
        for current in self.descendants(node_id):
            node = self._nodes.get(current)
            if node is not None and node.text:
                parts.append(node.text)
        return " ".join(" ".join(parts).split())

    def query(self, selector: str, *, visible_only: bool = True) -> tuple[int, ...]:
        """``querySelectorAll`` 的 Python 版（可见优先：有可见命中就只返回可见的）。"""
        parsed = _parse_selector(selector)
        if parsed is None:
            return ()
        steps, child_flags = parsed
        matched = tuple(
            node_id
            for node_id in self._nodes
            if self._matches_chain(node_id, steps, child_flags)
        )
        if visible_only:
            visible = tuple(
                node_id
                for node_id in matched
                if self._nodes[node_id].visible
            )
            if visible:
                return visible
        return matched

    def query_within(
        self, scope: int, selector: str, *, visible_only: bool = True
    ) -> tuple[int, ...]:
        """在 ``scope`` 子树内查询。"""
        return tuple(
            node_id
            for node_id in self.query(selector, visible_only=visible_only)
            if self.is_descendant(node_id, scope)
        )

    def _matches_chain(
        self,
        node_id: int,
        steps: tuple[_SelectorStep, ...],
        child_flags: tuple[bool, ...],
    ) -> bool:
        """整条选择器是否命中（从右往左匹配）。"""
        return self._matches_at(node_id, steps, child_flags, len(steps) - 1)

    def _matches_at(
        self,
        node_id: int,
        steps: tuple[_SelectorStep, ...],
        child_flags: tuple[bool, ...],
        index: int,
    ) -> bool:
        if not _step_matches(self._nodes.get(node_id), steps[index]):
            return False
        if index == 0:
            return True
        previous = index - 1
        parent = self.parent(node_id)
        if child_flags[index]:
            return parent >= 0 and self._matches_at(parent, steps, child_flags, previous)
        seen = 0
        while parent >= 0 and seen <= len(self._nodes):
            if self._matches_at(parent, steps, child_flags, previous):
                return True
            parent = self.parent(parent)
            seen += 1
        return False


def query_snapshot(
    candidate: SnapshotCandidate, selector: str, *, visible_only: bool = True
) -> tuple[int, ...]:
    """在候选快照上跑一条选择器，返回命中的节点号（供解析/单测/假页共用）。"""
    return _Tree(candidate).query(selector, visible_only=visible_only)


def node_selector(candidate: int, node: int) -> str:
    """快照节点的 DOM 标记选择器（JS 探针给每个序列化节点打的唯一标记）。"""
    return f"[{QUIZ_NODE_ATTRIBUTE}='{int(candidate)}:{int(node)}']"

# ---------------------------------------------------------------------------
# 纯函数层 2：快照 → 弹题语义（实测选择器全在这里；单测用真机 quiz.html 断言）
# ---------------------------------------------------------------------------


def _option_label(text: str) -> str:
    """选项文案归一：剥掉 ``A.`` / ``A、`` / ``1、`` 前缀 + 压空白 + casefold。"""
    return _OPTION_LABEL_PREFIX_RE.sub("", _collapse_text(text) or "").casefold()


def _is_true_label(text: str) -> bool:
    """选项文案是否像「正确/对/√/是/true」（判断题挑它）。"""
    label = _option_label(text)
    return any(label == word or label.startswith(word) for word in TRUE_TEXTS)


def _first_line(text: str) -> str:
    """取第一行非空文本（兜底题干用；上限 500 字符）。"""
    for line in (text or "").splitlines():
        collapsed = " ".join(line.split())
        if collapsed:
            return collapsed[:500]
    return ""


def _first_text(tree: _Tree, scope: int, selectors: Sequence[str]) -> str:
    """按优先级取第一个非空命中节点的子树文本。"""
    for selector in selectors:
        for node_id in tree.query_within(scope, selector):
            text = tree.subtree_text(node_id)
            if text:
                return text
    return ""


def _first_ids(tree: _Tree, scope: int, selectors: Sequence[str]) -> tuple[int, ...]:
    """按优先级取第一组非空命中节点。"""
    for selector in selectors:
        ids = tree.query_within(scope, selector)
        if ids:
            return ids
    return ()


def _innermost(tree: _Tree, node_ids: Sequence[int]) -> tuple[int, ...]:
    """只保留最内层节点（丢掉「包含其它命中节点」的容器，避免把 .options 当选项）。"""
    unique = tuple(dict.fromkeys(node_ids))
    return tuple(
        node_id
        for node_id in unique
        if not any(
            other != node_id and tree.is_descendant(other, node_id) for other in unique
        )
    )


@dataclass(frozen=True, slots=True)
class _RawOption:
    """解析过程中的选项原始数据（还没编全局序号）。"""

    node: int
    text: str
    checked: bool = False
    disabled: bool = False
    cls: tuple[str, ...] = ()
    rect: tuple[float, float, float, float] | None = None


def _raw_option(tree: _Tree, node_id: int) -> _RawOption:
    """读一个选项节点：文案 = 标签 + 答案（真机 ``A`` + ``对``），checked/disabled 取节点与后代。"""
    node = tree.node(node_id)
    label = _first_text(tree, node_id, QUIZ_OPTION_LABEL_SELECTORS)
    answer = _first_text(tree, node_id, QUIZ_OPTION_TEXT_SELECTORS)
    if label and answer:
        text = f"{label}、{answer}"
    else:
        text = answer or label or (tree.subtree_text(node_id) if node is not None else "")
    checked = bool(node.checked) if node is not None else False
    disabled = bool(node.disabled) if node is not None else False
    for child_id in tree.descendants(node_id)[1:]:
        child = tree.node(child_id)
        if child is None:
            continue
        checked = checked or child.checked
        disabled = disabled or child.disabled
    return _RawOption(
        node=node_id,
        text=_collapse_text(text) or "",
        checked=checked,
        disabled=disabled,
        cls=node.cls if node is not None else (),
        rect=node.rect if node is not None else None,
    )


def _options_from(tree: _Tree, node_ids: Sequence[int], *, question: int, start: int) -> list[QuizOption]:
    """把一组选项节点编成 :class:`QuizOption`（全局序号从 ``start`` 起）。"""
    options: list[QuizOption] = []
    for node_id in node_ids:
        raw = _raw_option(tree, node_id)
        if not raw.text:
            continue
        options.append(
            QuizOption(
                index=start + len(options),
                text=raw.text,
                checked=raw.checked,
                disabled=raw.disabled,
                question=question,
                node=raw.node,
                rect=raw.rect,
                cls=raw.cls,
            )
        )
    return options


def _parse_questions(tree: _Tree, root: int) -> tuple[QuizQuestion, ...]:
    """按实测结构解析题（``.ques .item`` 一题一条；解析不到返回空元组）。"""
    item_ids = _first_ids(tree, root, QUIZ_QUESTION_ITEM_SELECTORS)
    if not item_ids:
        return ()
    questions: list[QuizQuestion] = []
    next_index = 0
    for position, item_id in enumerate(item_ids):
        stem = _first_text(tree, item_id, QUIZ_STEM_SELECTORS)
        type_prefix = _first_text(tree, item_id, QUIZ_TYPE_SELECTORS)
        option_ids = _innermost(tree, _first_ids(tree, item_id, QUIZ_OPTION_SELECTORS))
        options = _options_from(tree, option_ids, question=position, start=next_index)
        next_index += len(options)
        questions.append(
            QuizQuestion(
                index=position,
                stem=stem,
                type_prefix=type_prefix,
                options=tuple(options),
            )
        )
    return tuple(questions)


def _parse_fallback_question(
    tree: _Tree, root: int, visible_text: str
) -> QuizQuestion | None:
    """老结构/未知结构的兜底：容器里直接找选项，题干退到「题干选择器 → 首行文本」。"""
    option_ids = _innermost(tree, _first_ids(tree, root, QUIZ_OPTION_SELECTORS))
    if not option_ids:
        return None
    options = _options_from(tree, option_ids, question=0, start=0)
    if not options:
        return None
    stem = _first_text(tree, root, QUIZ_STEM_SELECTORS)
    if not stem:
        stem = _first_line(visible_text)
    return QuizQuestion(
        index=0,
        stem=stem,
        type_prefix=_first_text(tree, root, QUIZ_TYPE_SELECTORS),
        options=tuple(options),
    )


def _detect_kind(
    tree: _Tree, questions: Sequence[QuizQuestion], root: int
) -> QuizKind:
    """判题型：题型前缀（最可靠，真机 ``[判断题]``）→ input 类型 → 对/错文案。"""
    type_text = " ".join(question.type_prefix for question in questions)
    if "判断" in type_text:
        return QuizKind.JUDGE
    if "多选" in type_text or "多项" in type_text:
        return QuizKind.MULTIPLE
    if "单选" in type_text or "单项" in type_text:
        return QuizKind.SINGLE
    has_checkbox = False
    has_radio = False
    for node_id in tree.descendants(root):
        node = tree.node(node_id)
        if node is None or node.tag != "input":
            continue
        input_type = node.attr_map.get("type", "").lower()
        if input_type == "checkbox":
            has_checkbox = True
        elif input_type == "radio":
            has_radio = True
    if has_checkbox:
        return QuizKind.MULTIPLE
    if has_radio:
        return QuizKind.SINGLE
    labels = tuple(
        _option_label(option.text)
        for question in questions
        for option in question.options
    )
    if labels and all(
        any(label == word or label.startswith(word) for word in JUDGE_TEXTS)
        for label in labels
    ):
        return QuizKind.JUDGE
    return QuizKind.UNKNOWN


#: AI 随堂练习的提示文案（标题之外的第二证据；不影响成绩是它最关键的属性）。
_AI_PRACTICE_TIPS: Final[tuple[str, ...]] = ("不影响您的课程成绩", "不影响您的成绩")


def _compact_text(text: str) -> str:
    """去掉全部空白并 casefold（「AI 随堂练习」/「AI随堂练习」归一）。"""
    return "".join((text or "").split()).casefold()


def _detect_ai_practice(title: str, container_text: str) -> tuple[bool, str | None]:
    """是不是 AI 随堂练习（标题命中优先，其次容器文本里的固定话术）。"""
    compact_title = _compact_text(title)
    compact_body = _compact_text(container_text)
    if compact_title and "随堂练习" in compact_title and "ai" in compact_title:
        return True, title or None
    if "ai随堂练习" in compact_body:
        return True, title or None
    if any(_compact_text(tip) in compact_body for tip in _AI_PRACTICE_TIPS):
        return True, title or None
    return False, title or None


# T26 平台判题反馈（真机 2026-12-16 13:50 答错：容器文本里出现「回答错误 正确答案: C」）：

#: 判题反馈短语（命中即认为这是平台反馈，不是题干/选项文案）。
QUIZ_FEEDBACK_WRONG: Final = "回答错误"
QUIZ_FEEDBACK_RIGHT: Final = "回答正确"
QUIZ_FEEDBACK_CORRECT: Final = "正确答案"
QUIZ_FEEDBACK_TEXTS: Final[tuple[str, ...]] = (
    QUIZ_FEEDBACK_WRONG,
    QUIZ_FEEDBACK_RIGHT,
    QUIZ_FEEDBACK_CORRECT,
)
#: 反馈文本截断长度（够放「回答错误 正确答案: C」，别把整道题干抄进日志/dump）。
QUIZ_FEEDBACK_TEXT_LIMIT: Final = 160
#: 「正确答案」后面那个值的三种形态（按优先级）：字母 → 对/错 → 其余短词。
_QUIZ_CORRECT_LETTER_RE: Final = re.compile(r"正确答案\s*[:：]?\s*([A-Za-z])(?![A-Za-z])")
_QUIZ_CORRECT_JUDGE_RE: Final = re.compile(r"正确答案\s*[:：]?\s*(正确|错误|对|错|√|×|✓|✗)")
_QUIZ_CORRECT_WORD_RE: Final = re.compile(r"正确答案\s*[:：]?\s*(?:是|为)?\s*([^\s，,。；;、]{1,24})")


def _parse_correct_answer_span(text: str) -> tuple[str | None, int]:
    """从容器文本里取「正确答案」的值与结束位置（字母 → 对/错 → 其它短词）。

    只从反馈短语**之后**的文本里找（题干里出现「正确答案」不算平台反馈）；
    没找到返回 ``(None, -1)``。
    """
    for pattern in (_QUIZ_CORRECT_LETTER_RE, _QUIZ_CORRECT_JUDGE_RE, _QUIZ_CORRECT_WORD_RE):
        match = pattern.search(text)
        if match is not None:
            value = _collapse_text(match.group(1))
            if value:
                return value, match.end()
    return None, -1


def parse_quiz_feedback(text: str) -> tuple[str, str | None]:
    """解析平台判题反馈：返回 ``(feedback_text, correct_answer)``，没有反馈返回 ``("", None)``。

    真机（T26，2026-12-16 13:50）：答错后弹层留在反馈页，容器文本里出现
    「回答错误 正确答案: C」；答对时平台直接关弹层（看不到反馈）。规则作答永远点第一个
    选项，所以这批反馈就是「规则作答准确率」的原始数据——写进日志与 dump meta 便于统计。
    """
    collapsed = _collapse_text(text) or ""
    if not collapsed:
        return "", None
    hit = next((phrase for phrase in QUIZ_FEEDBACK_TEXTS if phrase in collapsed), None)
    if hit is None:
        return "", None
    tail = collapsed[collapsed.index(hit) :]
    correct, end = _parse_correct_answer_span(tail)
    # 只取「反馈短语 → 正确答案」这一段：后面往往跟着「已提交」之类无关文案。
    snippet = tail[:end] if correct and end > 0 else tail[:QUIZ_FEEDBACK_TEXT_LIMIT]
    return snippet.strip(), correct


def _is_small_rect(rect: tuple[float, float, float, float] | None) -> bool:
    """矩形是否小到可以当「关闭按钮」（通用 close 选择器过滤用）。"""
    return rect is not None and rect[2] <= 120.0 and rect[3] <= 120.0


def _pick_submit(tree: _Tree, root: int) -> tuple[int | None, str | None]:
    """找提交按钮：先按实测选择器找，再按文案（提交作答/提交/确定/交卷）排序取最优。"""
    scored: list[tuple[int, int, int, int]] = []
    for selector_rank, selector in enumerate(QUIZ_SUBMIT_SELECTORS):
        for node_id in tree.query_within(root, selector):
            text = tree.subtree_text(node_id)
            if not text or len(text) > 20:
                continue
            text_rank = next(
                (rank for rank, word in enumerate(QUIZ_SUBMIT_TEXTS) if word in text),
                None,
            )
            if text_rank is None:
                continue
            scored.append((text_rank, selector_rank, len(text), node_id))
    if not scored:
        return None, None
    scored.sort()
    node_id = scored[0][3]
    return node_id, tree.subtree_text(node_id) or None


def _pick_close(tree: _Tree, root: int) -> int | None:
    """找关闭按钮（真机 ``.close-box`` 优先，其次 ``.close-box svg.icon-close``；通用 close 只认小矩形）。"""
    for selector in QUIZ_CLOSE_SELECTORS:
        for node_id in tree.query_within(root, selector):
            node = tree.node(node_id)
            if node is None:
                continue
            if selector == "[class*='close']" and not _is_small_rect(node.rect):
                continue
            return node_id
    return None


def _parse_candidate(candidate: SnapshotCandidate) -> QuizInfo | None:
    """把一个候选容器解析成 :class:`QuizInfo`（不判「像不像弹题」，那是下一步）。"""
    tree = _Tree(candidate)
    root = candidate.root
    root_node = tree.node(root)
    if root_node is None:
        return None
    container_rect = root_node.rect
    container_text = tree.subtree_text(root)
    title = _first_text(tree, root, QUIZ_TITLE_SELECTORS)
    is_ai_practice, ai_title = _detect_ai_practice(title, container_text)
    questions = _parse_questions(tree, root)
    if not questions:
        fallback = _parse_fallback_question(tree, root, candidate.visible_text)
        if fallback is not None:
            questions = (fallback,)
    options = tuple(option for question in questions for option in question.options)
    submit_node, submit_text = _pick_submit(tree, root)
    close_node = _pick_close(tree, root)
    submit_node_data = tree.node(submit_node) if submit_node is not None else None
    submit_rect = submit_node_data.rect if submit_node_data is not None else None
    # T26：提交按钮禁用态（disabled / aria-disabled / class 含 disabled）也是「平台已收下答案」的证据。
    submit_disabled = False
    if submit_node is not None:
        for node_id in tree.descendants(submit_node):
            node = tree.node(node_id)
            if node is None:
                continue
            if node.disabled or any("disabled" in token for token in node.cls):
                submit_disabled = True
                break
    close_rect = tree.node(close_node).rect if close_node is not None else None
    # T26：提交后留在反馈页才有的平台判题反馈（「回答错误 正确答案: C」）。
    feedback_text, correct_answer = parse_quiz_feedback(container_text)
    # T21：第二级关闭策略要点 svg.icon-close，遮罩策略要避开容器矩形，几何都从快照里取。
    icon_ids = tree.query_within(root, QUIZ_CLOSE_ICON_SELECTOR)
    close_icon_rect = tree.node(icon_ids[0]).rect if icon_ids else None
    first = questions[0] if questions else None
    return QuizInfo(
        kind=_detect_kind(tree, questions, root),
        options=options,
        questions=questions,
        question=(first.stem or None) if first is not None else None,
        type_prefix=first.type_prefix if first is not None else "",
        matched_selector=candidate.matched_selector or None,
        evidence=candidate.evidence,
        has_submit=submit_node is not None,
        submit_text=submit_text,
        has_close=close_node is not None,
        is_ai_practice=is_ai_practice,
        ai_title=ai_title,
        candidate_index=candidate.index,
        container_node=root,
        submit_node=submit_node,
        submit_rect=submit_rect,
        submit_disabled=submit_disabled,
        close_node=close_node,
        close_rect=close_rect,
        close_icon_rect=close_icon_rect,
        container_rect=container_rect,
        container_selector=QUIZ_CONTAINER_SELECTOR,
        container_class=candidate.container_class,
        container_html=candidate.html,
        visible_text=candidate.visible_text or container_text,
        feedback_text=feedback_text,
        correct_answer=correct_answer,
    )


def _looks_like_quiz(candidate: SnapshotCandidate, info: QuizInfo) -> bool:
    """候选容器是否真的是弹题（实测容器直接认；其余要「选项 ≥2 且像题」）。"""
    if candidate.matched_selector in QUIZ_AI_CONTAINER_SELECTORS:
        return True
    hinted = any(word in info.visible_text for word in QUIZ_HINT_WORDS)
    if len(info.options) >= 2:
        return hinted or info.has_submit
    return hinted and info.has_submit


def parse_quiz_snapshot(raw: object) -> QuizInfo | None:
    """把探针快照解析成 :class:`QuizInfo`；没有弹题 / 结构不可信返回 None。

    候选按 JS 给的优先级依次尝试（实测容器 → 老候选 → 放宽 → 通用弹层），
    命中第一个「看起来是弹题」的就返回（同一时刻只处理一个弹层）。
    """
    for candidate in parse_snapshot(raw):
        info = _parse_candidate(candidate)
        if info is None:
            continue
        if _looks_like_quiz(candidate, info):
            return info
    return None


def select_rule_targets(quiz: QuizInfo) -> tuple[int, ...]:
    """规则策略选哪些选项：单选/未知 → 每题第一个；多选 → 全选；判断 → 「正确」。"""
    groups = (
        tuple(question.options for question in quiz.questions)
        if quiz.questions
        else (quiz.options,)
    )
    targets: list[int] = []
    for options in groups:
        enabled = tuple(option for option in options if not option.disabled)
        if not enabled:
            continue
        if quiz.kind is QuizKind.MULTIPLE:
            targets.extend(option.index for option in enabled)
        elif quiz.kind is QuizKind.JUDGE:
            picked = next(
                (option for option in enabled if _is_true_label(option.text)),
                enabled[0],
            )
            targets.append(picked.index)
        else:
            targets.append(enabled[0].index)
    return tuple(targets)

# ---------------------------------------------------------------------------
# 页面能力投影
# ---------------------------------------------------------------------------


@runtime_checkable
class QuizPage(Protocol):
    """quiz 真正需要的页面能力（Playwright Page 的子集；单测可传假对象）。"""

    def locator(self, selector: str) -> Any: ...

    async def evaluate(self, expression: str, arg: Any = None) -> Any: ...

# ---------------------------------------------------------------------------
# 检测
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# T21 内容就绪（题目异步加载）：容器内计数严格限定在容器内部
#
# 真机 2026-12-16 10:09：弹层刚出现时容器里的 .ques 是空的（内容异步加载），
# 而 selector_hits 的 .options .option = 4 全在**容器外面**。所以：
#   1. 计数/解析只用 container.locator(inner)（或等价的容器内后代选择器）；
#   2. 命中容器后先等内容就绪（有上限），未就绪也返回（关闭不需要内容）。
# ---------------------------------------------------------------------------


def _quiz_container_selector(quiz: QuizInfo) -> str:
    """定位「这道题的容器」的选择器：优先实测容器（平台原生 class），其次探针标记。"""
    if quiz.matched_selector in QUIZ_AI_CONTAINER_SELECTORS:
        return str(quiz.matched_selector)
    return quiz.container_selector or QUIZ_CONTAINER_SELECTOR


async def _scoped_count(page: QuizPage, container: str, inner: str) -> int | None:
    """容器**内部**的元素个数（``container.locator(inner).count()``）；读不到返回 None。

    为什么不用整页 ``page.locator(inner).count()``：真机 2026-12-16 10:09 的 dump 里
    ``.options .option`` 整页 4 命中、容器内 0 命中（那 4 个在页面其它区域），
    按整页计数会把别处的选项算到这道题上。
    """
    factory = getattr(page, "locator", None)
    if factory is None:
        return None
    try:
        root = factory(container)
        scoped = getattr(root, "locator", None)
        if scoped is not None:
            return int(await _maybe_await(scoped(inner).count()))
    except Exception as err:  # noqa: BLE001 - 链式 locator 不可用就退回组合选择器
        LOGGER.debug("容器内计数（链式 locator）失败，退回组合选择器：%s", err)
    try:
        return int(await _maybe_await(factory(f"{container} {inner}").count()))
    except Exception as err:  # noqa: BLE001 - 页面不支持 locator 时按「读不到」处理
        LOGGER.debug("容器内计数失败（%s %s）：%s", container, inner, err)
        return None


async def container_content_counts(
    page: QuizPage, quiz: QuizInfo
) -> tuple[int, int] | None:
    """容器内 ``(.ques .item, .options .option)`` 计数；两项都读不到返回 None。"""
    container = _quiz_container_selector(quiz)
    items = await _scoped_count(page, container, QUIZ_READY_SELECTORS[0])
    options = await _scoped_count(page, container, QUIZ_READY_SELECTORS[1])
    if items is None and options is None:
        return None
    return (max(0, items or 0), max(0, options or 0))


def _counts_ready(counts: tuple[int, int] | None) -> bool:
    """容器内有题或选项就算内容就绪。"""
    return counts is not None and (counts[0] > 0 or counts[1] > 0)


def _with_counts(quiz: QuizInfo, counts: tuple[int, int] | None) -> QuizInfo:
    """把容器内计数与 content_ready 写进 QuizInfo（读不到时保守判「未就绪」）。"""
    if counts is None:
        return replace(quiz, content_ready=False)
    return replace(
        quiz,
        content_ready=_counts_ready(counts),
        container_item_count=counts[0],
        container_option_count=counts[1],
    )


async def _wait_content_ready(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    ready_wait_s: float,
    poll_s: float,
    clock: ClockFn,
    sleep: SleepFn,
    should_cancel: Callable[[], bool] | None = None,
) -> QuizInfo:
    """等内容就绪（上限 ``ready_wait_s``，时钟/等待可注入）；未就绪也返回。

    就绪后**重新探测一次**再返回：首次解析发生在内容加载前，``options`` 一定是空的，
    不重新解析就等于把「异步加载」误判成「没有选项」。
    """
    counts = await container_content_counts(page, quiz)
    waited = 0.0
    _raise_if_cancelled(should_cancel)
    if counts is None:
        # 页面不支持容器内计数（没有 locator）：退回快照口径，别做无意义的空等
        return _with_counts(quiz, (len(quiz.questions), len(quiz.options)))
    if not _counts_ready(counts) and ready_wait_s > 0.0:
        deadline = clock() + ready_wait_s
        while True:
            _raise_if_cancelled(should_cancel)
            remaining = deadline - clock()
            if remaining <= 0.0:
                break
            await sleep(min(poll_s if poll_s > 0.0 else remaining, remaining))
            _raise_if_cancelled(should_cancel)
            waited = max(0.0, ready_wait_s - max(0.0, deadline - clock()))
            counts = await container_content_counts(page, quiz)
            if _counts_ready(counts):
                break
    if _counts_ready(counts):
        # 就绪后重读一次，保证两项计数来自同一时刻的 DOM（刚渲染完可能只读到一半）
        normalized = await container_content_counts(page, quiz)
        if normalized is not None:
            counts = normalized
    info = _with_counts(quiz, counts)
    if info.content_ready and not info.options:
        _raise_if_cancelled(should_cancel)
        fresh = await detect_quiz(page)  # 内容就绪后重新解析（不能递归等，wait_ready 默认 False）
        if fresh is not None:
            info = _with_counts(fresh, counts)
            LOGGER.info("弹题内容就绪后重新解析：%d 个选项", len(info.options))
    if info.content_ready:
        LOGGER.info(
            "弹题内容已就绪（等了 %.1fs）：容器内题/选项=%d/%d，解析到 %d 个选项",
            waited,
            info.container_item_count,
            info.container_option_count,
            len(info.options),
        )
    else:
        LOGGER.info(
            "弹题内容 %.1fs 内没有就绪（容器内题/选项=%s）：作答需要内容，解析不到就转人工",
            ready_wait_s,
            counts,
        )
    return info


async def detect_quiz(
    page: QuizPage,
    *,
    wait_ready: bool = False,
    ready_wait_s: float | None = None,
    poll_s: float | None = None,
    clock: ClockFn | None = None,
    sleep: SleepFn | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> QuizInfo | None:
    """探测课中弹题；没有弹题 / 页面不支持 / 探针抛错都返回 None。

    探针是「只读 + 打标记」：不会点击、不会提交，可以安全地在每个播放轮询周期调用。
    解析失败（页面还是老结构、DOM 被平台重绘）时返回 None，由播放层按普通干扰处理。

    T21（真机 2026-12-16 10:09）：命中容器时题目内容可能还在异步加载（``.ques`` 是空的），
    所以 ``wait_ready=True`` 时先等容器内内容就绪（``QUIZ_READY_SELECTORS`` > 0，上限
    ``ready_wait_s`` 默认 :data:`QUIZ_READY_WAIT_S`），就绪后重新解析一次再返回；
    没就绪也返回（关闭不需要内容）。默认 ``wait_ready=False``：只读轮询（wisdom 每个
    周期都探一次）不能被内容等待拖慢。

    Args:
        page: 播放页（Playwright Page 或同构假对象）。
        wait_ready: 是否等容器内内容就绪（只有「准备处理这道题」的调用方该传 True）。
        ready_wait_s: 等内容就绪的上限（秒；None = QUIZ_READY_WAIT_S）。
        poll_s: 就绪轮询间隔（秒；None = QUIZ_POLL_S）。
        clock / sleep: 时钟与等待（测试注入虚拟时钟）。
        should_cancel: R-03 控制回调：命中就立即停止等内容，返回 ``None``（不抛异常）。
    """
    evaluator = getattr(page, "evaluate", None)
    if evaluator is None:
        return None
    if _cancel_requested(should_cancel):
        return None
    try:
        raw = await _maybe_await(evaluator(QUIZ_PROBE_JS, dict(QUIZ_PROBE_SPEC)))
    except Exception as err:  # noqa: BLE001 - 探测失败按「没有弹题」降级，由停滞/干扰上限兜底
        LOGGER.debug("弹题探测失败（按无弹题继续）：%s", err)
        return None
    info = parse_quiz_snapshot(raw)
    if info is None or not wait_ready:
        return info
    wait_s = QUIZ_READY_WAIT_S if ready_wait_s is None else max(0.0, float(ready_wait_s))
    interval = QUIZ_POLL_S if poll_s is None else max(0.0, float(poll_s))
    try:
        return await _wait_content_ready(
            page,
            info,
            ready_wait_s=wait_s,
            poll_s=interval,
            clock=clock or _default_clock,
            sleep=sleep or _default_sleep,
            should_cancel=should_cancel,
        )
    except _QuizCancelled:
        # 内容等待期间收到停止/暂停：返回 None（调用方用 should_cancel / should_stop 再判一次）
        return None

# ---------------------------------------------------------------------------
# 真实鼠标点击 + 命中测试（禁止 DOM 合成点击）
# ---------------------------------------------------------------------------


class _ClickErrorKind(StrEnum):
    """一次点击失败的性质（决定对外是 CLICK_BLOCKED 还是 CLICK_FAILED）。"""

    #: 点击坐标被别的元素挡住（遮罩/浮层）：点下去只会点到遮罩上。
    BLOCKED = "blocked"
    #: 目标节点已不在 DOM 上（平台重绘把快照句柄换掉了）：必须重新探测才能再点（T23）。
    STALE = "stale"
    #: 其它失败（没有 mouse 能力 / 超时 / 抛错）。
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class _ClickError:
    """点击失败结论（带人话原因）。"""

    kind: _ClickErrorKind
    reason: str


def _click_failed(reason: str) -> _ClickError:
    return _ClickError(_ClickErrorKind.FAILED, reason)


def _click_blocked(reason: str) -> _ClickError:
    return _ClickError(_ClickErrorKind.BLOCKED, reason)


def _click_stale(reason: str) -> _ClickError:
    """目标节点已不在 DOM（平台重绘）：调用方重新探测后再点，别把旧句柄当结论。"""
    return _ClickError(_ClickErrorKind.STALE, reason)


async def _hit_test(
    page: QuizPage, point: tuple[float, float], selector: str
) -> Mapping[str, object] | None:
    """问浏览器：这个坐标最上层是谁；读不到返回 None（不阻塞点击，由 Playwright 自己校验）。"""
    evaluator = getattr(page, "evaluate", None)
    if evaluator is None:
        return None
    try:
        raw = await _maybe_await(evaluator(QUIZ_HIT_TEST_JS, [point[0], point[1], selector]))
    except Exception:  # noqa: BLE001 - 命中测试失败不阻塞点击
        return None
    return raw if isinstance(raw, Mapping) else None


async def _click_point(
    page: QuizPage,
    *,
    point: tuple[float, float],
    selector: str,
    label: str,
    click_timeout_ms: int,
    require_inside: bool = True,
) -> _ClickError | None:
    """真实鼠标点一个坐标；点前 ``elementFromPoint`` 命中测试（禁止 DOM 合成点击）。

    * 页面没有 ``mouse``（纯假对象）→ 直接失败：**不用 locator.click 兜底**，合成点击
      （``isTrusted=false``）在真机会被平台拦，静默降级只会重犯「点了没反应」的错；
    * ``require_inside=True``（点按钮/选项）：坐标必须落在目标元素（或子元素）里，
      被遮罩挡住 → ``BLOCKED``（上层把原因写进 human.required）；
    * ``require_inside=False``（点容器外遮罩）：坐标必须**不在**目标元素里；
    * 点击本身超时（页面卡死）→ ``FAILED``（有上限，绝不挂死）。
    """
    mouse = getattr(page, "mouse", None)
    if mouse is None:
        return _click_failed(
            f"页面对象没有 mouse 能力，拒绝用 DOM 合成点击点{label}（isTrusted=false 会被平台拦）"
        )
    hit = await _hit_test(page, point, selector)
    if hit is not None:
        if hit.get("target") is False:
            # T23：平台重绘会把探针标记的节点整棵换掉 —— 这是「句柄失效」而不是一般失败，
            # 上层要重新探测拿最新句柄再点（真机 12:10 就是这里报「已不在 DOM 上」）。
            return _click_stale(f"{label}已不在 DOM 上（平台重绘）：{selector}")
        inside = bool(hit.get("inside"))
        if require_inside and not inside:
            tag = str(hit.get("tag") or "?")
            cls = str(hit.get("cls") or "")
            return _click_blocked(
                f"点{label}的坐标 ({point[0]:.0f}, {point[1]:.0f}) 被遮挡"
                f"（最上层是 <{tag}> class={cls}），真实鼠标会点到遮罩上"
            )
        if not require_inside and inside:
            return _click_blocked(
                f"点{label}的坐标 ({point[0]:.0f}, {point[1]:.0f}) 落在弹层里"
                "（会点到弹题本身），换一个点"
            )
    timeout_s = max(1, int(click_timeout_ms)) / 1000.0
    try:
        await asyncio.wait_for(_maybe_await(mouse.click(point[0], point[1])), timeout=timeout_s)
    except TimeoutError:
        return _click_failed(f"真实鼠标点{label}超时（{click_timeout_ms}ms）")
    except Exception as err:  # noqa: BLE001 - 点不动是常见失败，按结论返回而不是抛出
        return _click_failed(f"真实鼠标点{label}失败：{type(err).__name__}: {err}")
    return None


async def _click_node(
    page: QuizPage,
    *,
    selector: str,
    rect: tuple[float, float, float, float] | None,
    label: str,
    click_timeout_ms: int,
) -> _ClickError | None:
    """用真实鼠标点一个快照节点（坐标 = 矩形中心）；几何校验在这里，点击走 ``_click_point``。"""
    if rect is None:
        return _click_failed(f"{label}没有几何信息（rect=None），点不了")
    x, y, width, height = rect
    if width < 2.0 or height < 2.0:
        return _click_failed(f"{label}尺寸 {width:g}x{height:g}，不可点（可能被隐藏/未渲染）")
    return await _click_point(
        page,
        point=(x + width / 2.0, y + height / 2.0),
        selector=selector,
        label=label,
        click_timeout_ms=click_timeout_ms,
    )


def _option_at(quiz: QuizInfo, index: int) -> QuizOption | None:
    """按标记序号取选项（找不到返回 None，调用方自己兜文案）。"""
    return next((option for option in quiz.options if option.index == index), None)


#: 平台可能用的选中态 class token（真机尚未证实；见到即认为选中）。
_DIRECT_CHECKED_TOKENS: Final[tuple[str, ...]] = (
    "checked",
    "selected",
    "is-checked",
    "is-selected",
    "current",
    "is-current",
)


def _option_selected(quiz: QuizInfo, option: QuizOption) -> bool:
    """读一次选项选中态（**仅诊断用**，T24：绝不再作为作答成败判据）。

    真机 2026-12-16 13:14：选项点完后这里读不到任何 selected class / aria-checked，但用户
    截图显示 A 已经是选中样式（蓝色圆点）——平台用样式/伪元素表达选中，class 不变。所以
    这个函数只把读数写进日志 / dump 的 info 字段，成功判据是「提交 + 弹层消失」。
    """
    label = _option_label(option.text)
    for candidate in quiz.options:
        same = candidate.index == option.index or (
            bool(label) and _option_label(candidate.text) == label
        )
        if not same:
            continue
        if candidate.checked:
            return True
        if any(token in _DIRECT_CHECKED_TOKENS for token in candidate.cls):
            return True
        gained = tuple(token for token in candidate.cls if token not in option.cls)
        if not gained:
            continue
        siblings = tuple(other for other in quiz.options if other.index != candidate.index)
        if all(
            not any(token == shared for shared in other.cls)
            for token in gained
            for other in siblings
        ):
            LOGGER.info(
                "选项 %s 点后多出 class token %s（平台选中态样式未收录，按 class 变化判为已选中）",
                candidate.index,
                gained,
            )
            return True
    return False


def _selection_note_text(notes: Sequence[str]) -> str:
    """把选中态读数拼成成功说明里的 info 字段（T24：只记录，不作判据）。"""
    if not notes:
        return ""
    return "（选中态读数仅记录，不作判据：" + "；".join(notes) + "）"


async def _quiz_container_gone(page: QuizPage) -> bool:
    """弹层容器标记是否已从 DOM 消失（探针读不到时的第二重判据，避免假成功）。

    探针在命中的容器上打过 :data:`QUIZ_CONTAINER_SELECTOR` 标记，所以「标记节点 0 个」
    是比「探针返回 found=false」更接近真相的信号：探针 evaluate 抛错时也会返回 None，
    那时容器可能还在（平台把页面切了一下），不能当成功。
    """
    try:
        locator = page.locator(QUIZ_CONTAINER_SELECTOR)
        return int(await _maybe_await(locator.count())) <= 0
    except Exception:  # noqa: BLE001 - 页面不支持 locator 时退回探针结论
        return True


async def _measured_container_gone(page: QuizPage, quiz: QuizInfo) -> bool | None:
    """实测容器（平台原生 class，不依赖探针标记）是否已不存在 / 不可见。

    返回 ``None`` 表示这道题不是实测容器命中的（老结构），调用方退回探针 + 标记判据。
    「关闭/提交后有没有消失」用平台自己的选择器判，比用探针标记更可信：
    标记每次探测都会先清空再重打，探测失败时会被误读成「已消失」（假成功）。
    """
    if quiz.matched_selector not in QUIZ_AI_CONTAINER_SELECTORS:
        return None
    for selector in QUIZ_AI_CONTAINER_SELECTORS:
        try:
            locator = page.locator(selector)
            count = int(await _maybe_await(locator.count()))
        except Exception:  # noqa: BLE001 - 读不到就退回探针判据
            return None
        if count <= 0:
            return True
        checked = False
        for index in range(min(count, 3)):
            try:
                visible = bool(await _maybe_await(locator.nth(index).is_visible()))
            except Exception:  # noqa: BLE001 - 单个节点读不到就跳过
                continue
            checked = True
            if visible:
                return False
        if checked:
            return True
        return None
    return True


async def _quiz_dismissed(page: QuizPage, quiz: QuizInfo) -> bool:
    """这道弹题是否已经消失（AI 练习优先按实测容器判；其余按容器节点 + 探针 + 标记）。"""
    measured = await _measured_container_gone(page, quiz)
    if measured is not None:
        return measured
    if quiz.candidate_index is not None and quiz.container_node is not None:
        try:
            locator = page.locator(node_selector(quiz.candidate_index, quiz.container_node))
            if int(await _maybe_await(locator.count())) <= 0:
                return True
        except Exception:  # noqa: BLE001 - 退回探针判据
            pass
    return await detect_quiz(page) is None and await _quiz_container_gone(page)


async def _wait_quiz_gone(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    timeout_s: float,
    poll_s: float,
    clock: ClockFn,
    sleep: SleepFn,
    should_cancel: Callable[[], bool] | None = None,
) -> bool:
    """限时等这道弹题消失（实测容器 / 容器节点 / 探针多重判据；上限 timeout_s）。"""
    deadline = clock() + timeout_s
    while True:
        _raise_if_cancelled(should_cancel)
        if await _quiz_dismissed(page, quiz):
            return True
        remaining = deadline - clock()
        if remaining <= 0.0:
            return False
        await sleep(min(poll_s if poll_s > 0.0 else remaining, remaining))
        _raise_if_cancelled(should_cancel)


def _strategy_rejection(strategy: str | None) -> str | None:
    """策略层的前置拒绝条件；返回 None 表示可以自动处理。"""
    if strategy is None:
        return "没有指定作答策略（strategy=None），直接转人工"
    if strategy == "ai":
        return "AI 作答策略未接入（本机不联网，按规则化路径走人工兜底）"
    if strategy != "rule":
        return f"未知作答策略 {strategy!r}（只支持 rule / ai / None），转人工"
    return None

# ---------------------------------------------------------------------------
# 策略（T23）：两种弹题都默认真实鼠标作答 + 提交；关闭只作显式可选的兜底
# ---------------------------------------------------------------------------


async def _bounding_box_with_timeout(node: Any, timeout_ms: int) -> Any:
    """读 ``bounding_box`` 并显式传 timeout（R-02）；再用 ``asyncio.wait_for`` 加一道硬上限。

    Playwright 的 ``Locator.bounding_box(timeout=None)`` 默认等 30s（会击穿每步 2s / 整次
    激活 6s 的预算）；这里传当次动作的毫秒预算，并把真实等待封顶在预算 + 1s。只接受无参
    ``bounding_box()`` 的测试桩（TypeError: unexpected keyword）退回无参调用。
    """
    budget_ms = max(1, int(timeout_ms))
    guard_s = budget_ms / 1000.0 + 1.0

    async def _call() -> Any:
        try:
            return await _maybe_await(node.bounding_box(timeout=budget_ms))
        except TypeError:
            return await _maybe_await(node.bounding_box())

    try:
        return await asyncio.wait_for(_call(), timeout=guard_s)
    except TimeoutError:
        LOGGER.debug("bounding_box 超时（%dms），按读不到几何处理", budget_ms)
        return None


async def _locator_rect(
    page: QuizPage, selector: str, *, timeout_ms: int = QUIZ_CLICK_TIMEOUT_MS
) -> tuple[float, float, float, float] | None:
    """读元素**当前**几何（``locator.first.bounding_box()``）；读不到返回 None。

    为什么不只用快照 rect：T21 的关闭策略要在点之前重新读一次（弹层可能被平台重绘，
    快照里的节点标记/矩形会过期）。

    R-02：``bounding_box()`` 必须显式传 timeout —— 不传会用会话默认 30s，选择器缺失/
    重绘时白等 30s，击穿每步 2s / 整次激活 6s 的预算。这里传当次动作的毫秒预算，
    并用 ``asyncio.wait_for`` 再加一道真实时钟硬上限。
    """
    factory = getattr(page, "locator", None)
    if factory is None:
        return None
    try:
        locator = factory(selector)
        first = getattr(locator, "first", locator)
        box = await _bounding_box_with_timeout(first, timeout_ms)
    except Exception as err:  # noqa: BLE001 - 几何读不到就退回快照 rect
        LOGGER.debug("读 %s 的几何失败（退回快照 rect）：%s", selector, err)
        return None
    if not isinstance(box, Mapping):
        return None
    try:
        return (float(box["x"]), float(box["y"]), float(box["width"]), float(box["height"]))
    except (KeyError, TypeError, ValueError):
        return None


async def _click_selector_center(
    page: QuizPage,
    *,
    selector: str,
    fallback_rect: tuple[float, float, float, float] | None,
    label: str,
    click_timeout_ms: int,
) -> _ClickError | None:
    """点元素几何中心：先读当前 bounding_box，读不到退回快照 rect（真实鼠标 + 命中测试）。"""
    rect = await _locator_rect(page, selector, timeout_ms=click_timeout_ms)
    if rect is None:
        rect = fallback_rect
    if rect is None:
        return _click_failed(f"{label}没有几何信息（找不到 {selector}），点不了")
    x, y, width, height = rect
    if width < 2.0 or height < 2.0:
        return _click_failed(f"{label}尺寸 {width:g}x{height:g}，不可点（可能被隐藏/未渲染）")
    return await _click_point(
        page,
        point=(x + width / 2.0, y + height / 2.0),
        selector=selector,
        label=label,
        click_timeout_ms=click_timeout_ms,
    )


async def _press_escape(page: QuizPage, *, click_timeout_ms: int) -> _ClickError | None:
    """按 Escape 关弹层（真实按键事件；有上限，没有 keyboard 能力就明确失败）。"""
    keyboard = getattr(page, "keyboard", None)
    press = getattr(keyboard, "press", None)
    if press is None:
        return _click_failed("页面对象没有 keyboard 能力，按不了 Escape")
    timeout_s = max(1, int(click_timeout_ms)) / 1000.0
    try:
        await asyncio.wait_for(_maybe_await(press("Escape")), timeout=timeout_s)
    except TimeoutError:
        return _click_failed(f"按 Escape 超时（{click_timeout_ms}ms）")
    except Exception as err:  # noqa: BLE001 - 按键失败也是常见结论
        return _click_failed(f"按 Escape 失败：{type(err).__name__}: {err}")
    return None


def _viewport_size(page: object) -> tuple[float, float]:
    """读视口尺寸（读不到用 QUIZ_DEFAULT_VIEWPORT）。"""
    raw = getattr(page, "viewport_size", None)
    if isinstance(raw, Mapping):
        try:
            width, height = float(raw["width"]), float(raw["height"])
        except (KeyError, TypeError, ValueError):
            pass
        else:
            if width >= 2.0 and height >= 2.0:
                return width, height
    return QUIZ_DEFAULT_VIEWPORT


def _point_in_rect(
    point: tuple[float, float],
    rect: tuple[float, float, float, float],
    *,
    padding: float = 0.0,
) -> bool:
    """点是否落在矩形里（可加 padding 把边界也算进去）。"""
    x, y, width, height = rect
    return (
        x - padding <= point[0] <= x + width + padding
        and y - padding <= point[1] <= y + height + padding
    )


def _mask_click_point(
    viewport: tuple[float, float],
    container: tuple[float, float, float, float] | None,
) -> tuple[float, float]:
    """挑一个「在容器矩形外面、又贴着视口边缘」的点（点遮罩用）。"""
    width, height = viewport
    margin = QUIZ_MASK_CLICK_MARGIN_PX
    candidates = (
        (margin, margin),
        (max(margin, width - margin), margin),
        (margin, max(margin, height - margin)),
        (max(margin, width - margin), max(margin, height - margin)),
        (width / 2.0, margin),
        (margin, height / 2.0),
    )
    for point in candidates:
        if container is None or not _point_in_rect(
            point, container, padding=QUIZ_MASK_CLICK_MARGIN_PX
        ):
            return point
    # 容器铺满视口（某些平台弹层是全屏遮罩）：退到角上，命中测试会判「落在弹层里」
    return (margin, margin)


async def _click_mask(
    page: QuizPage, quiz: QuizInfo, *, click_timeout_ms: int
) -> _ClickError | None:
    """点容器外遮罩（视口边缘、避开容器矩形）：有些平台的弹层只监听遮罩关闭。"""
    container_selector = _quiz_container_selector(quiz)
    rect = quiz.container_rect
    if rect is None:
        rect = await _locator_rect(page, container_selector, timeout_ms=click_timeout_ms)
    point = _mask_click_point(_viewport_size(page), rect)
    return await _click_point(
        page,
        point=point,
        selector=container_selector,
        label="容器外遮罩",
        click_timeout_ms=click_timeout_ms,
        require_inside=False,
    )


async def _run_close_strategy(
    page: QuizPage,
    quiz: QuizInfo,
    strategy: str,
    *,
    click_timeout_ms: int,
) -> tuple[_ClickError | None, str]:
    """执行一条关闭策略；返回 ``(失败, 人话标签)``（失败为 None = 动作已发出）。"""
    if strategy == "close-box":
        label = "点「.close-box」关闭按钮"
        failure = await _click_selector_center(
            page,
            selector=QUIZ_CLOSE_BOX_SELECTOR,
            fallback_rect=quiz.close_rect,
            label=label,
            click_timeout_ms=click_timeout_ms,
        )
        return failure, label
    if strategy == "close-icon":
        label = "点「svg.icon-close」图标"
        failure = await _click_selector_center(
            page,
            selector=QUIZ_CLOSE_ICON_SELECTOR,
            fallback_rect=quiz.close_icon_rect,
            label=label,
            click_timeout_ms=click_timeout_ms,
        )
        return failure, label
    if strategy == "escape":
        label = "按 Escape"
        return await _press_escape(page, click_timeout_ms=click_timeout_ms), label
    label = "点容器外遮罩"
    return await _click_mask(page, quiz, click_timeout_ms=click_timeout_ms), label


async def _reprobe_quiz(page: QuizPage) -> QuizInfo | None:
    """重新探测弹层（实时 DOM）；探测不到 / 抛错返回 None（不把异常抛给播放循环）。

    T23：平台重绘后旧快照的节点标记/几何全部失效，点选与提交前都必须用它拿**最新**句柄。
    """
    try:
        return await detect_quiz(page)
    except Exception as err:  # noqa: BLE001 - 重探失败按「读不到」处理，由调用方判 STALE
        LOGGER.debug("重新探测弹题失败（按读不到处理）：%s", err)
        return None


# ---------------------------------------------------------------------------
# T26 提交后三段式：等自动消失 → 平台已收下答案就点 × 关反馈页 → 都失败才转人工
# ---------------------------------------------------------------------------


def _feedback_note(quiz: QuizInfo) -> str:
    """平台判题反馈的一句话（没有反馈返回空串；拼进 result.reason）。"""
    if not quiz.feedback_text:
        return ""
    return f"（平台反馈：{quiz.feedback_text}）"


def _log_feedback(quiz: QuizInfo) -> str:
    """把平台判题反馈写进日志（T26：规则作答准确率统计的原始数据），返回同一句话。

    日志里同时给出 ``feedback_text`` 与单独解析出来的 ``correct_answer``（dump meta 同名字段），
    以后统计「规则作答准确率」时不用再正则回放日志。
    """
    note = _feedback_note(quiz)
    if note:
        LOGGER.info(
            "平台判题反馈：%s%s",
            quiz.feedback_text,
            f"；correct_answer={quiz.correct_answer}" if quiz.correct_answer else "",
        )
    return note


def _submit_settled(quiz: QuizInfo) -> bool:
    """提交按钮是否已经变「已提交」/禁用（= 平台已收下答案，再点提交没有意义）。

    真机（T26）：答错后按钮从「提交作答」变「已提交」且是禁用态，此时唯一出口是点右上角 ×；
    T24 的「提交后没消失就重试提交」在这条路径上只是把同一个禁用按钮再点一次（真机 35s 白等）。
    """
    if quiz.submit_disabled:
        return True
    text = quiz.submit_text or ""
    return any(token in text for token in QUIZ_SUBMIT_DONE_TEXTS)


async def _click_close_handle(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    click_timeout_ms: int,
) -> tuple[_ClickError | None, str]:
    """真实鼠标点关闭入口：``.close-box`` 优先、``svg.icon-close`` 次之（每次重读几何 + 命中测试）。

    只有「点击动作本身没发出去」（句柄失效 / 被遮挡 / 鼠标异常）才换下一个入口；
    点击发出去了但弹层没消失是「策略无效」，由调用方决定重试（别在一次尝试里连点多个入口）。
    """
    last: _ClickError | None = None
    for selector, fallback_rect, label in (
        (QUIZ_CLOSE_BOX_SELECTOR, quiz.close_rect, "点「.close-box」关闭按钮"),
        (QUIZ_CLOSE_ICON_SELECTOR, quiz.close_icon_rect, "点「svg.icon-close」图标"),
    ):
        failure = await _click_selector_center(
            page,
            selector=selector,
            fallback_rect=fallback_rect,
            label=label,
            click_timeout_ms=click_timeout_ms,
        )
        if failure is None:
            return None, label
        last = failure
        LOGGER.info("%s没点出去（换下一个关闭入口）：%s", label, failure.reason)
    return last, "点关闭按钮"


async def _dismiss_feedback_page(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    close_timeout_s: float,
    poll_s: float,
    click_timeout_ms: int,
    clock: ClockFn,
    sleep: SleepFn,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """提交后留在反馈页：真实鼠标点右上角关闭（最多 ``QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS`` 次）。

    真机事实（T26）：答对时平台自己关弹层；答错时弹层变成反馈页（「回答错误 正确答案: C」），
    永远不关 —— 必须显式点 ×。每次尝试前重新探测（平台重绘后旧句柄/旧几何全部失效），
    并重新读 ``bounding_box`` 几何 + ``elementFromPoint`` 命中测试，绝不合成点击。
    返回 ``(是否已关闭, 人话说明)``。
    """
    notes: list[str] = []
    current = quiz
    timeout_s = max(0.0, float(close_timeout_s))
    for attempt in range(1, QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS + 1):
        _raise_if_cancelled(should_cancel)
        fresh = await _reprobe_quiz(page)
        if fresh is None:
            if await _quiz_dismissed(page, current):
                return True, f"第 {attempt} 次点关闭前弹层已消失"
        else:
            current = fresh
            _log_feedback(current)
        failure, label = await _click_close_handle(
            page, current, click_timeout_ms=click_timeout_ms
        )
        if failure is not None:
            notes.append(f"第 {attempt} 次{label}点不动：{failure.reason}")
            LOGGER.info(
                "提交后点关闭失败（第 %d/%d 次）：%s",
                attempt,
                QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS,
                failure.reason,
            )
            continue
        if await _wait_quiz_gone(
            page,
            current,
            timeout_s=timeout_s,
            poll_s=poll_s,
            clock=clock,
            sleep=sleep,
            should_cancel=should_cancel,
        ):
            LOGGER.info(
                "提交后留在反馈页：真实鼠标%s，弹层在 %.1fs 内消失（第 %d/%d 次）",
                label,
                timeout_s,
                attempt,
                QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS,
            )
            return True, label
        notes.append(f"第 {attempt} 次{label}后 {timeout_s:g}s 内弹层没消失")
        LOGGER.info(
            "提交后点关闭无效（第 %d/%d 次）：%s 后弹层仍在",
            attempt,
            QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS,
            label,
        )
    return False, "；".join(notes) or "关闭失败（原因未知）"


def _match_option(quiz: QuizInfo, index: int, text: str) -> QuizOption | None:
    """在最新快照里找「同一个选项」：序号 + 标签都一致才算同一个。

    平台重绘后序号一般不变，但如果序号位置上的选项标签都变了（平台重排/换题），
    就按标签文案重新找（同一题内 A/B/C/D 唯一），绝不闷头点旧序号。
    """
    option = _option_at(quiz, index)
    label = _option_label(text)
    if option is not None:
        if not label or _option_label(option.text) == label:
            return option
    if not label:
        return option
    return next(
        (candidate for candidate in quiz.options if _option_label(candidate.text) == label),
        None,
    )


async def _try_dismiss(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    close_timeout_s: float,
    poll_s: float,
    click_timeout_ms: int,
    clock: ClockFn,
    sleep: SleepFn,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[QuizResult | None, str]:
    """非 AI 普通弹题显式开启关闭时的四级策略；返回 ``(成功结论, 失败原因)``。

    T23：只有 ``prefer_close_non_ai=True`` 才会走到这里（默认两种弹题都直接作答）。
    AI 随堂练习**永不**进这个函数：真机 2026-12-16 12:10 已证明它的关闭入口全部无效
    （4 策略 × 2 轮 8 次点击弹层仍在），而且点击过程触发平台重绘、把可作答的选项句柄捣碎。

    策略顺序（T21，每步最多 ``QUIZ_CLOSE_STEP_TIMEOUT_S`` 确认消失，整轮最多
    ``QUIZ_CLOSE_ROUNDS`` 轮）：

    1. 点 ``.close-box`` 几何中心（真实鼠标 + 命中测试）；
    2. 点 ``svg.icon-close`` 中心；
    3. 按 ``Escape``；
    4. 点容器外遮罩（视口边缘坐标，避开容器矩形）。

    T23 加固：**每条策略执行前重新探测容器**——平台重绘后快照里的节点标记与几何都会过期，
    拿旧句柄去点只会点到空气（真机就是这么报「已不在 DOM 上」的）。探测到弹层没了 = 关闭成功。
    """
    title = quiz.ai_title or "普通弹题"
    step_timeout = min(close_timeout_s, QUIZ_CLOSE_STEP_TIMEOUT_S)
    notes: list[str] = []
    if not quiz.has_close:
        notes.append("没有找到关闭按钮（.close-box / svg.icon-close）")
    current = quiz
    for round_index in range(1, QUIZ_CLOSE_ROUNDS + 1):
        for strategy in QUIZ_CLOSE_STRATEGIES:
            _raise_if_cancelled(should_cancel)
            # T23：策略执行前重新探测容器（防平台重绘后旧句柄/旧几何失效）
            fresh = await _reprobe_quiz(page)
            if fresh is None:
                if await _quiz_dismissed(page, current):
                    LOGGER.info(
                        "关闭尝试期间弹层已消失（第 %d 轮 %s 前重新探测不到）",
                        round_index,
                        strategy,
                    )
                    return (
                        QuizResult(
                            status=QuizStatus.DISMISSED,
                            reason=f"{title}在关闭尝试期间消失（重新探测不到弹层），按关闭成功处理",
                            quiz=current,
                        ),
                        "",
                    )
                notes.append(
                    f"第 {round_index} 轮 {strategy} 前重新探测不到弹层但容器仍在（STALE）"
                )
                continue
            current = fresh
            failure, label = await _run_close_strategy(
                page, current, strategy, click_timeout_ms=click_timeout_ms
            )
            if failure is not None:
                notes.append(f"第 {round_index} 轮{label}失败：{failure.reason}")
                LOGGER.info(
                    "关闭策略失败（第 %d 轮）：%s —— %s",
                    round_index,
                    label,
                    failure.reason,
                )
                continue
            if await _wait_quiz_gone(
                page,
                current,
                timeout_s=step_timeout,
                poll_s=poll_s,
                clock=clock,
                sleep=sleep,
                should_cancel=should_cancel,
            ):
                reason = (
                    f"{title}已用真实鼠标{label}，弹层在 {step_timeout:g}s 内消失（未作答）"
                )
                LOGGER.info("弹题已关闭（第 %d 轮 %s）", round_index, strategy)
                return QuizResult(status=QuizStatus.DISMISSED, reason=reason, quiz=current), ""
            notes.append(f"第 {round_index} 轮{label}后 {step_timeout:g}s 内弹层没消失")
            LOGGER.info("关闭策略无效（第 %d 轮）：%s 后弹层仍在", round_index, label)
    # 失败原因要能一眼看出根因（没有关闭按钮 / 被遮挡 / 重绘），所以保留第一条 + 最近几条
    summary = notes if len(notes) <= 8 else [notes[0], *notes[-7:]]
    return None, "；".join(summary) or "关闭失败（原因未知）"


async def _answer_with_rule(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    dismiss_timeout_s: float,
    post_submit_auto_dismiss_s: float,
    close_timeout_s: float,
    poll_s: float,
    click_timeout_ms: int,
    clock: ClockFn,
    sleep: SleepFn,
    should_cancel: Callable[[], bool] | None = None,
) -> QuizResult:
    """规则作答主流程：**每次点选/提交前重新探测**（取最新句柄）→ 真实鼠标点击 → 提交 →
    确认弹层消失（T24 成功判据）。

    T23 真机（2026-12-16 12:10）：点关闭按钮时平台把弹层重绘了，旧快照里的
    ``data-lumina-quiz-node`` 标记全部失效（点选直接报「已不在 DOM 上」）。所以这里
    **绝不复用**调用方传进来的旧快照节点：

    1. 开始作答前重新探测一次（拿实时快照，规则目标按实时选项算）；
    2. 每一次点选、每一次提交前都重新探测，用最新快照的句柄/几何去点；
    3. 点击命中测试说「节点不在 DOM」= STALE，重新探测后再点（次数上限
       ``QUIZ_REPROBE_ATTEMPTS``）；鼠标异常 / 被遮挡 = CLICK_FAILED / CLICK_BLOCKED；
    4. 重新探测到容器还在、选项却全没了/对不上 = REDRAWN（平台重绘改了结构），不再闷头点旧节点；
    5. **T24/T26 成功判据 = 提交 + 弹层消失**：提交后用 ``_quiz_dismissed``（优先
       ``_measured_container_gone`` 按平台原生容器判，平台重绘不影响判定）等弹层消失
       （上限 ``post_submit_auto_dismiss_s``，默认 4s；真机答对时平台自己关）；还在就看
       提交按钮是否已「已提交」/禁用（平台已收下答案，真机答错时就是这样）→ 真实鼠标点
       × 关反馈页（上限 ``close_timeout_s``，失败重试 1 次）→ `ANSWERED_WITH_CLOSE`；
       提交按钮仍可点（第一次没被接受）才重新探测重试提交 1 次；关闭两次都失败才
       NOT_DISMISSED。点完选项读不到 selected 态**不再**判失败（真机平台用样式/伪元素
       表达选中，class 不变），读数只写进日志/dump 的 info 字段。
    """
    # 1) 作答前重新探测：上游快照可能来自关闭尝试/内容等待之前，节点标记会过期。
    _raise_if_cancelled(should_cancel)
    current = quiz
    fresh = await _reprobe_quiz(page)
    if fresh is not None:
        current = fresh
    elif await _quiz_dismissed(page, quiz):
        return QuizResult(
            status=QuizStatus.ANSWERED,
            reason="开始作答前弹层已消失（平台已收题）",
            quiz=quiz,
        )
    if not current.options:
        return QuizResult(
            status=QuizStatus.NEED_HUMAN,
            reason=(
                "弹题里解析不到任何可点选项（内容未就绪 / DOM 结构未知），已转人工"
                f"（实时快照容器内题/选项={current.container_item_count}/"
                f"{current.container_option_count}）"
            ),
            quiz=current,
        )
    targets = tuple(
        option
        for option in (
            _option_at(current, index) for index in select_rule_targets(current)
        )
        if option is not None
    )
    if not targets:
        return QuizResult(
            status=QuizStatus.NEED_HUMAN,
            reason="弹题选项全部不可点（disabled），转人工",
            quiz=current,
        )
    selected: list[int] = []
    #: T24 选中态读数（info）：只进日志/成功说明，绝不参与成败判定。
    selection_notes: list[str] = []
    for target in targets:
        _raise_if_cancelled(should_cancel)
        clicked = target
        for attempt in range(1, QUIZ_REPROBE_ATTEMPTS + 1):
            # 2) 每次点选前重新探测：平台重绘后旧节点标记不可点（T23 真机根因）。
            fresh = await _reprobe_quiz(page)
            if fresh is None:
                if await _quiz_dismissed(page, current):
                    return QuizResult(
                        status=QuizStatus.ANSWERED,
                        reason=f"点选选项 {target.index}（{target.text}）前弹层自己消失，平台已收题",
                        quiz=current,
                        selected=tuple(selected),
                    )
                return QuizResult(
                    status=QuizStatus.STALE,
                    reason=(
                        f"点选选项 {target.index}（{target.text}）前重新探测不到弹层，但容器仍在："
                        "快照句柄已失效（STALE）"
                    ),
                    quiz=current,
                    selected=tuple(selected),
                )
            current = fresh
            clicked = _match_option(current, target.index, target.text)
            if clicked is None or clicked.node is None:
                if not current.options:
                    return QuizResult(
                        status=QuizStatus.REDRAWN,
                        reason=(
                            f"重新探测到弹层还在，但选项全没了（平台重绘了弹层，选项 {target.index}"
                            "的句柄已失效）：REDRAWN"
                        ),
                        quiz=current,
                        selected=tuple(selected),
                    )
                return QuizResult(
                    status=QuizStatus.REDRAWN,
                    reason=(
                        f"重新探测后找不到选项 {target.index}（{target.text}）："
                        "弹层被平台重绘、选项结构变了（REDRAWN）"
                    ),
                    quiz=current,
                    selected=tuple(selected),
                )
            if current.candidate_index is None:
                return QuizResult(
                    status=QuizStatus.NEED_HUMAN,
                    reason="弹题快照缺少候选序号，拿不到可点句柄，转人工",
                    quiz=current,
                    selected=tuple(selected),
                )
            failure = await _click_node(
                page,
                selector=node_selector(current.candidate_index, clicked.node),
                rect=clicked.rect,
                label=f"选项 {clicked.index}（{clicked.text}）",
                click_timeout_ms=click_timeout_ms,
            )
            if failure is not None:
                if failure.kind is _ClickErrorKind.STALE:
                    # 命中测试说节点已不在 DOM：重新探测后再点，绝不能拿旧句柄当结论。
                    LOGGER.info(
                        "点选前句柄失效（平台重绘），重新探测后再点（第 %d/%d 次）：%s",
                        attempt,
                        QUIZ_REPROBE_ATTEMPTS,
                        failure.reason,
                    )
                    if attempt >= QUIZ_REPROBE_ATTEMPTS:
                        return QuizResult(
                            status=QuizStatus.STALE,
                            reason=(
                                f"点选选项 {target.index}（{target.text}）失败：{failure.reason}"
                                f"（STALE，已重新探测 {QUIZ_REPROBE_ATTEMPTS} 次）"
                            ),
                            quiz=current,
                            selected=tuple(selected),
                        )
                    continue
                status = (
                    QuizStatus.CLICK_BLOCKED
                    if failure.kind is _ClickErrorKind.BLOCKED
                    else QuizStatus.CLICK_FAILED
                )
                return QuizResult(
                    status=status,
                    reason=f"点选选项 {target.index}（{target.text}）失败：{failure.reason}",
                    quiz=current,
                    selected=tuple(selected),
                )
            # T24：点击已经发出，就**不再回去复核 selected 态**。真机 2026-12-16 13:14：
            # 日志判「未选中（平台没接收这次点击）」，可用户截图显示 A 已变成选中样式
            # （蓝色圆点）——平台用样式/伪元素表达选中，class/aria 都读不到。成功与否只由
            # 「提交 + 弹层消失」判，选中态读数只写进日志/dump 的 info 字段。
            break
        selected.append(clicked.index)
        # 点完轻等一下再读一次快照：仅记录选中态（info），绝不用它判失败。
        await sleep(poll_s)
        _raise_if_cancelled(should_cancel)
        after = await _reprobe_quiz(page)
        if after is None:
            if await _quiz_dismissed(page, current):
                return QuizResult(
                    status=QuizStatus.ANSWERED,
                    reason=(
                        f"点选选项 {clicked.index}（{clicked.text}）后弹层自己消失，"
                        "平台已收题" + _selection_note_text(selection_notes)
                    ),
                    quiz=current,
                    selected=tuple(selected),
                )
            selection_notes.append(
                f"选项 {clicked.index}（{clicked.text}）点击后探针读不到（容器仍在）"
            )
            continue
        current = after
        observed = _option_selected(current, clicked)
        note = (
            f"选项 {clicked.index}（{clicked.text}）点击后选中态读数="
            f"{'已选中' if observed else '未读到 selected token'}"
        )
        selection_notes.append(note)
        LOGGER.info(
            "%s（T24：平台可能用样式/伪元素表达选中，class 不变；该读数只记录，不作成败判据）",
            note,
        )

    # 3) 提交：重新定位提交按钮再点（平台可能已重绘，绝不复用旧节点）。
    #    T26 三段式（真机：答对平台自动关弹层、答错留在反馈页）：
    #    a) 点提交 → 等平台自己关，上限 post_submit_auto_dismiss_s（默认 4s）→ ANSWERED；
    #    b) 还在 → 读提交按钮状态：「已提交」/禁用 = 平台已收下答案 → 真实鼠标点 × 关反馈页
    #       （≤close_timeout_s 确认消失）→ ANSWERED_WITH_CLOSE；
    #    c) 关闭失败 → 重试 1 次 → 仍失败才 NOT_DISMISSED；
    #    提交按钮仍是「提交作答」可点 = 第一次没被平台接受 → 才保留 T24 的「重试提交 1 次」。
    submit_attempts = max(1, int(QUIZ_SUBMIT_ATTEMPTS))
    auto_dismiss_s = max(0.0, float(post_submit_auto_dismiss_s))
    selection_text = _selection_note_text(selection_notes)
    not_dismissed_reason = ""
    for submit_attempt in range(1, submit_attempts + 1):
        _raise_if_cancelled(should_cancel)
        fresh = await _reprobe_quiz(page)
        if fresh is None:
            if await _quiz_dismissed(page, current):
                return QuizResult(
                    status=QuizStatus.ANSWERED,
                    reason="点选完选项后弹层自己消失（平台自动收题）" + selection_text,
                    quiz=current,
                    selected=tuple(selected),
                )
            # 探针读不到但容器还在：可能只是平台重绘中的一瞬间 —— 还有重试额度就再探测
            # 一次（可能拿回句柄继续提交），额度用完才按 STALE 判。
            if submit_attempt < submit_attempts:
                not_dismissed_reason = "提交后重新探测不到弹层（容器仍在）"
                LOGGER.info("%s：重新探测并重试提交（%d/%d）", not_dismissed_reason, submit_attempt + 1, submit_attempts)
                continue
            return QuizResult(
                status=QuizStatus.STALE,
                reason="提交前重新探测不到弹层（容器仍在）：快照句柄已失效（STALE）",
                quiz=current,
                selected=tuple(selected),
            )
        current = fresh
        if not current.has_submit or current.submit_node is None:
            if await _quiz_dismissed(page, current):
                return QuizResult(
                    status=QuizStatus.ANSWERED,
                    reason="点选完选项后弹层自己消失（平台自动收题）" + selection_text,
                    quiz=current,
                    selected=tuple(selected),
                )
            autosubmit_s = min(dismiss_timeout_s, QUIZ_AUTOSUBMIT_WAIT_S)
            if await _wait_quiz_gone(
                page,
                current,
                timeout_s=autosubmit_s,
                poll_s=poll_s,
                clock=clock,
                sleep=sleep,
                should_cancel=should_cancel,
            ):
                return QuizResult(
                    status=QuizStatus.ANSWERED,
                    reason=(
                        "点完选项后弹层自己消失（没有提交按钮，平台自动收题）" + selection_text
                    ),
                    quiz=current,
                    selected=tuple(selected),
                )
            return QuizResult(
                status=QuizStatus.SUBMIT_FAILED,
                reason=(
                    "实时快照里找不到「提交作答/提交/确定/交卷」按钮"
                    f"（已重新探测 {submit_attempt} 次），已选项没有提交入口，转人工"
                ),
                quiz=current,
                selected=tuple(selected),
            )
        if current.candidate_index is None:
            return QuizResult(
                status=QuizStatus.SUBMIT_FAILED,
                reason="实时快照缺少候选序号，拿不到提交按钮句柄，转人工",
                quiz=current,
                selected=tuple(selected),
            )
        # 点提交：句柄失效（平台重绘）时重新探测再点，次数上限 QUIZ_REPROBE_ATTEMPTS。
        label = f"提交按钮（{current.submit_text or '提交'}）"
        failure: _ClickError | None = None
        submit_gone = False
        for click_attempt in range(1, QUIZ_REPROBE_ATTEMPTS + 1):
            _raise_if_cancelled(should_cancel)
            label = f"提交按钮（{current.submit_text or '提交'}）"
            failure = await _click_node(
                page,
                selector=node_selector(current.candidate_index, current.submit_node),
                rect=current.submit_rect,
                label=label,
                click_timeout_ms=click_timeout_ms,
            )
            if failure is None:
                break
            if failure.kind is not _ClickErrorKind.STALE:
                break
            if click_attempt >= QUIZ_REPROBE_ATTEMPTS:
                break
            LOGGER.info("提交按钮句柄失效（平台重绘），重新探测后再点：%s", failure.reason)
            refreshed = await _reprobe_quiz(page)
            if refreshed is None:
                if await _quiz_dismissed(page, current):
                    return QuizResult(
                        status=QuizStatus.ANSWERED,
                        reason="点选完选项后弹层自己消失（平台自动收题）" + selection_text,
                        quiz=current,
                        selected=tuple(selected),
                    )
                submit_gone = True
                break
            if (
                not refreshed.has_submit
                or refreshed.submit_node is None
                or refreshed.candidate_index is None
            ):
                submit_gone = True
                break
            current = refreshed
        if submit_gone:
            return QuizResult(
                status=QuizStatus.SUBMIT_FAILED,
                reason=(
                    "平台重绘后提交按钮消失（实时快照里找不到提交入口），"
                    "已选项没有提交出口，转人工"
                ),
                quiz=current,
                selected=tuple(selected),
            )
        if failure is not None:
            return QuizResult(
                status=QuizStatus.SUBMIT_FAILED,
                reason=f"{label}点不动：{failure.reason}",
                quiz=current,
                selected=tuple(selected),
            )
        # 3a) 提交后先等平台自己关弹层：真机答对时平台会自己关，答错时永远不关（留在反馈页）。
        if await _wait_quiz_gone(
            page,
            current,
            timeout_s=auto_dismiss_s,
            poll_s=poll_s,
            clock=clock,
            sleep=sleep,
            should_cancel=should_cancel,
        ):
            return QuizResult(
                status=QuizStatus.ANSWERED,
                reason=(
                    "真实鼠标作答 + 提交成功，"
                    f"弹层在 {auto_dismiss_s:g}s 内自动消失（提交 {submit_attempt} 次）"
                    + selection_text
                ),
                quiz=current,
                selected=tuple(selected),
            )
        # 3b) 弹层还在：重新探测读提交按钮状态 + 平台判题反馈（答错显示「回答错误 正确答案: C」）。
        after = await _reprobe_quiz(page)
        if after is not None:
            current = after
        # 反馈同时写日志（dump meta 里也有 feedback_text / correct_answer，便于统计准确率）。
        feedback_note = _log_feedback(current)
        if _submit_settled(current):
            submit_text = current.submit_text or "已提交"
            LOGGER.info(
                "提交后弹层没自动消失，但提交按钮已是「%s」（平台已收下答案）："
                "弹层变成反馈页，改真实鼠标点右上角关闭",
                submit_text,
            )
            closed, close_note = await _dismiss_feedback_page(
                page,
                current,
                close_timeout_s=close_timeout_s,
                poll_s=poll_s,
                click_timeout_ms=click_timeout_ms,
                clock=clock,
                sleep=sleep,
                should_cancel=should_cancel,
            )
            if closed:
                return QuizResult(
                    status=QuizStatus.ANSWERED_WITH_CLOSE,
                    reason=(
                        "真实鼠标作答 + 提交成功（提交按钮变"
                        f"「{submit_text}」= 平台已收下答案），弹层是反馈页不会自动关："
                        f"{close_note}，弹层在 {close_timeout_s:g}s 内消失"
                        f"（提交 {submit_attempt} 次）" + selection_text + feedback_note
                    ),
                    quiz=current,
                    selected=tuple(selected),
                )
            return QuizResult(
                status=QuizStatus.NOT_DISMISSED,
                reason=(
                    f"已作答并提交成功（提交按钮变「{submit_text}」= 平台已收下答案），"
                    "弹层留在反馈页；但真实鼠标"
                    f"点关闭 {QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS} 次都没能让它消失（{close_note}）"
                    + feedback_note
                    + "，转人工"
                ),
                quiz=current,
                selected=tuple(selected),
            )
        # 3c) 提交按钮仍是「提交作答」可点 = 第一次提交没被平台接受 → 保留 T24 的重试提交 1 次。
        not_dismissed_reason = (
            f"第 {submit_attempt} 次点击「{current.submit_text or '提交'}」后 "
            f"{auto_dismiss_s:g}s 内弹层没消失、提交按钮仍可点（判为没被平台接受）"
        )
        if submit_attempt < submit_attempts:
            LOGGER.info(
                "提交后弹层没消失（%s）：重新探测并重试提交（%d/%d）",
                not_dismissed_reason,
                submit_attempt + 1,
                submit_attempts,
            )
    return QuizResult(
        status=QuizStatus.NOT_DISMISSED,
        reason=(
            f"已作答并点击「{current.submit_text or '提交'}」{submit_attempts} 次，但 "
            f"{auto_dismiss_s:g}s 内弹层都没有消失（提交可能被校验拦下；"
            f"{not_dismissed_reason}），转人工"
        ),
        quiz=current,
        selected=tuple(selected),
    )



async def _reload_resume_after_close_failure(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    close_note: str,
    reload_resume: ReloadResumeFn | None,
    dismiss_timeout_s: float,
    poll_s: float,
    clock: ClockFn,
    sleep: SleepFn,
    should_cancel: Callable[[], bool] | None = None,
) -> QuizResult | None:
    """T21 关闭全失败兜底（只在 ``prefer_close_non_ai=True`` 的非 AI 普通弹题路径上）：
    重载课程页 + 重新激活当前课时（每课时最多一次）。

    返回：

    * ``RELOAD_RESUMED``：重载 + 重新激活成功且弹层已消失 → 续播；
    * ``NEED_HUMAN``：重载成功但弹层仍在（不再盲目作答，直接转人工）；
    * ``None``：没有重载能力 / 重载或激活失败 → 调用方**回到作答前重新探测弹层**再作答
      （T23：重载可能已经把 DOM 换了一茬，旧快照不能再用）。
    """
    if reload_resume is None:
        return None
    _raise_if_cancelled(should_cancel)
    title = quiz.ai_title or "普通弹题"
    LOGGER.warning("弹题关闭策略全部失败（%s）：重载课程页并重新激活当前课时续播", close_note)
    try:
        reloaded = bool(await reload_resume())
    except Exception as err:  # noqa: BLE001 - 重载失败不能炸掉播放循环
        LOGGER.warning("重载续播抛出异常（退回作答）：%s", err)
        return None
    _raise_if_cancelled(should_cancel)
    if not reloaded:
        LOGGER.warning("重载续播不可用或失败（页面不支持 reload / 重新激活没成功），退回作答")
        return None
    # 重载把整棵 DOM 换掉了：旧快照的探针标记/容器节点全部失效，所以先重新探测，
    # 用**重载后的**快照判「弹层还在不在」（否则旧标记 0 命中会被误判成「已消失」）。
    refreshed = await _reprobe_quiz(page)
    if refreshed is None:
        if await _quiz_container_gone(page):
            return QuizResult(
                status=QuizStatus.RELOAD_RESUMED,
                reason=(
                    f"{title}关闭策略全部失败（{close_note}）；已重载课程页并重新激活当前课时续播，"
                    "重载后弹层已消失"
                ),
                quiz=quiz,
            )
        # 探针读不到但容器标记还在：按「还在」处理，别假成功
        refreshed = quiz
    gone = await _wait_quiz_gone(
        page,
        refreshed,
        timeout_s=dismiss_timeout_s,
        poll_s=poll_s,
        clock=clock,
        sleep=sleep,
        should_cancel=should_cancel,
    )
    if gone:
        return QuizResult(
            status=QuizStatus.RELOAD_RESUMED,
            reason=(
                f"{title}关闭策略全部失败（{close_note}）；已重载课程页并重新激活当前课时续播，"
                "重载后弹层已消失"
            ),
            quiz=refreshed,
        )
    remaining = await _reprobe_quiz(page)
    if remaining is None and await _quiz_container_gone(page):
        # 标记容器与探针都读不到：按「已消失」处理（页面刚重载，DOM 正在重建）
        return QuizResult(
            status=QuizStatus.RELOAD_RESUMED,
            reason=(
                f"{title}关闭策略全部失败（{close_note}）；已重载课程页并重新激活当前课时续播，"
                "重载后探针读不到弹层"
            ),
            quiz=refreshed,
        )
    return QuizResult(
        status=QuizStatus.NEED_HUMAN,
        reason=(
            f"{title}关闭策略全部失败（{close_note}），重载课程页并重新激活后弹层仍然在"
            "（每课时只重载一次，避免死循环），转人工"
        ),
        quiz=remaining or refreshed,
    )



async def _handle(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    strategy: str | None,
    prefer_close_non_ai: bool,
    reload_resume: ReloadResumeFn | None,
    dismiss_timeout_s: float,
    post_submit_auto_dismiss_s: float,
    close_timeout_s: float,
    poll_s: float,
    click_timeout_ms: int,
    clock: ClockFn,
    sleep: SleepFn,
    should_cancel: Callable[[], bool] | None = None,
) -> QuizResult:
    """按策略处理一次弹题：默认直接作答；仅显式开启时普通弹题才先关闭（T23）。"""
    _raise_if_cancelled(should_cancel)
    rejection = _strategy_rejection(strategy)
    if rejection is not None:
        return QuizResult(status=QuizStatus.NEED_HUMAN, reason=rejection, quiz=quiz)
    close_note = ""
    # T23：AI 随堂练习**绝不再尝试关闭**（真机 8 次点击全无效且触发平台重绘）。
    # 非 AI 普通弹题默认也直接作答；只有显式 prefer_close_non_ai=True 才先试四级关闭。
    if quiz.is_ai_practice:
        LOGGER.info("AI 随堂练习不尝试关闭（真机证据：4 策略 × 2 轮全无效且触发平台重绘），直接作答 + 提交")
        if not quiz.has_options:
            # 关闭这几轮原本能等来异步内容；现在直接作答，所以作答前再补一次探测
            refreshed = await _reprobe_quiz(page)
            if refreshed is not None and refreshed.has_options:
                LOGGER.info(
                    "AI 随堂练习内容在作答前已就绪：重新解析到 %d 个选项",
                    len(refreshed.options),
                )
                quiz = refreshed
    elif prefer_close_non_ai:
        dismissed, close_note = await _try_dismiss(
            page,
            quiz,
            close_timeout_s=close_timeout_s,
            poll_s=poll_s,
            click_timeout_ms=click_timeout_ms,
            clock=clock,
            sleep=sleep,
            should_cancel=should_cancel,
        )
        if dismissed is not None:
            return dismissed
        reloaded_result = await _reload_resume_after_close_failure(
            page,
            quiz,
            close_note=close_note,
            reload_resume=reload_resume,
            dismiss_timeout_s=dismiss_timeout_s,
            poll_s=poll_s,
            clock=clock,
            sleep=sleep,
            should_cancel=should_cancel,
        )
        if reloaded_result is not None:
            return reloaded_result
        _raise_if_cancelled(should_cancel)
        # T23：关闭/重载都失败后，回到作答前重新探测弹层（重载可能换了 DOM，旧快照不能用）。
        LOGGER.info("普通弹题关闭失败（%s），回到作答前重新探测弹层，改走真实鼠标作答 + 提交", close_note)
        refreshed = await _reprobe_quiz(page)
        if refreshed is not None:
            if refreshed.signature != quiz.signature:
                LOGGER.info(
                    "重新探测到的弹层与旧快照不同（重载/重绘过）：%d 个选项",
                    len(refreshed.options),
                )
            quiz = refreshed
    result = await _answer_with_rule(
        page,
        quiz,
        dismiss_timeout_s=dismiss_timeout_s,
        post_submit_auto_dismiss_s=post_submit_auto_dismiss_s,
        close_timeout_s=close_timeout_s,
        poll_s=poll_s,
        click_timeout_ms=click_timeout_ms,
        clock=clock,
        sleep=sleep,
        should_cancel=should_cancel,
    )
    if close_note:
        result = replace(
            result,
            reason=f"普通弹题关闭失败（{close_note}），改走作答：{result.reason}",
        )
    return result


async def answer_quiz(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    strategy: str | None = "rule",
    prefer_close_non_ai: bool | None = None,
    reload_resume: ReloadResumeFn | None = None,
    dump_dir: str | Path | None = None,
    dismiss_timeout_s: float | None = None,
    post_submit_auto_dismiss_s: float | None = None,
    close_timeout_s: float | None = None,
    poll_s: float | None = None,
    click_timeout_ms: int | None = None,
    clock: ClockFn | None = None,
    sleep: SleepFn | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> QuizResult:
    """按策略处理一道弹题，返回带人话原因的结论（不抛异常）。

    策略（T23 口径：两种弹题都**默认直接作答**，关闭只作可选兜底）：

    1. **AI 随堂练习**（容器/标题命中）→ **不做任何关闭点击**，直接真实鼠标作答 + 提交。
       真机 2026-12-16 12:10：4 种关闭策略 × 2 轮共 8 次点击全部无效，且点击触发平台重绘
       把选项句柄捣碎；平台本意就是提交后自己关弹层。
    2. **非 AI 普通弹题**（默认）→ 同一条规则作答路径：

       * 单选 / 未知题型：每题点第一个可见选项；
       * 多选：每题全选；
       * 判断：每题选文案为「正确/对/√/是/true」的那个；
       * **每次点选 / 提交前都重新探测**（平台重绘后旧快照句柄失效）；
       * **T24**：点完选项**不再复核 selected 态**（真机平台用样式/伪元素表达选中，class
         不变，读不到不等于没选中），读数只写进日志/dump 的 info 字段；
       * 提交按钮按「提交作答/提交/确定/交卷」重新定位，点完先等平台自己关弹层
         （``post_submit_auto_dismiss_s``，默认 4s；真机答对时就是这样关的）= ANSWERED；
         弹层还在且提交按钮已变「已提交」/禁用（**平台已收下答案**，真机答错时留在反馈页）
         → 真实鼠标点右上角 ×（``.close-box`` 优先、``svg.icon-close`` 次之）关掉
         = ANSWERED_WITH_CLOSE；点关不动重试 1 次，仍失败才 NOT_DISMISSED；
         提交按钮仍是「提交作答」可点 = 第一次没被平台接受 → 才重试提交 1 次（T24 口径）。
       * 平台判题反馈（「回答错误」「正确答案」「回答正确」）解析进 ``feedback_text`` /
         ``correct_answer``：写日志与 dump meta，用于统计规则作答准确率。
    3. 只有显式 ``prefer_close_non_ai=True``（默认取 :data:`QUIZ_PREFER_CLOSE_NON_AI`=False）
       时，普通弹题才**先尝试关闭**：T21 四级策略（``.close-box`` → ``svg.icon-close`` →
       ``Escape`` → 容器外遮罩；每步 2s、最多 2 轮，**每条策略前重新探测容器**）→ 关闭全失败
       且给了 ``reload_resume`` → 重载课程页 + 重新激活当前课时续播 → 重载失败则重新探测后作答。

    所有点击都是 ``page.mouse.click(坐标)`` + 命中测试（合成点击会被平台拦，见模块 docstring）。
    任何失败（解析不到选项 / 命中被遮挡 / 句柄失效 STALE / 弹层重绘 REDRAWN / 鼠标异常 /
    没提交入口 / 两次提交后弹层仍不消失 / 异常）都返回非 ok 的 QuizResult 并带明确 reason；
    给了 ``dump_dir`` 时还会顺手落一份 DOM 采集（meta 的 note 里带作答结论与选中态读数）。

    Args:
        page: 播放页（Playwright Page 或同构假对象；需要 ``locator`` / ``evaluate`` / ``mouse``）。
        quiz: :func:`detect_quiz` 得到的弹题快照。
        strategy: ``"rule"``（默认）/ ``"ai"``（未接入，转人工）/ ``None``（不自动处理，转人工）。
        prefer_close_non_ai: 非 AI 普通弹题是否先尝试关闭（None = 用模块默认 False）。
            AI 随堂练习**永远不关闭**，这个开关对它无效。
        reload_resume: 「重载课程页 + 重新激活当前课时」回调（只有显式开启关闭时才用）。
            ``None`` = 没有重载能力（直接退到作答）。由播放层用适配器接线，quiz 不认识具体平台。
        dump_dir: 失败时落 DOM 的目录（None = 不落）。
        dismiss_timeout_s: 等弹层消失的上限（秒，默认 QUIZ_DISMISS_TIMEOUT_S）。
        post_submit_auto_dismiss_s: 提交后等「平台自己关弹层」的上限（秒，默认
            QUIZ_POST_SUBMIT_AUTO_DISMISS_S=4；超过它就去读提交按钮状态 + 点 × 关反馈页）。
        close_timeout_s: 点关闭后等弹层消失的上限（秒，默认 QUIZ_CLOSE_TIMEOUT_S）。
        poll_s: 轮询间隔（秒，默认 QUIZ_POLL_S）。
        click_timeout_ms: 单次真实鼠标点击上限（毫秒，默认 QUIZ_CLICK_TIMEOUT_MS）。
        clock / sleep: 时钟与等待（测试注入虚拟时钟；生产默认单调时钟 + asyncio.sleep）。
        should_cancel: R-03 控制回调（停止 / 暂停 / 时长上限）：在各等待点与每次点击/提交前
            检查，命中立即返回 :attr:`QuizStatus.CANCELLED`（不是失败、不转人工）。
    """
    timer = clock or _default_clock
    waiter = sleep or _default_sleep
    started = timer()
    timeout_s = (
        QUIZ_DISMISS_TIMEOUT_S if dismiss_timeout_s is None else max(0.0, float(dismiss_timeout_s))
    )
    auto_dismiss_s = (
        QUIZ_POST_SUBMIT_AUTO_DISMISS_S
        if post_submit_auto_dismiss_s is None
        else max(0.0, float(post_submit_auto_dismiss_s))
    )
    close_timeout = (
        QUIZ_CLOSE_TIMEOUT_S if close_timeout_s is None else max(0.0, float(close_timeout_s))
    )
    interval = QUIZ_POLL_S if poll_s is None else max(0.0, float(poll_s))
    click_ms = QUIZ_CLICK_TIMEOUT_MS if click_timeout_ms is None else max(1, int(click_timeout_ms))
    prefer_close = (
        QUIZ_PREFER_CLOSE_NON_AI if prefer_close_non_ai is None else bool(prefer_close_non_ai)
    )
    try:
        result = await _handle(
            page,
            quiz,
            strategy=strategy,
            prefer_close_non_ai=prefer_close,
            reload_resume=reload_resume,
            dismiss_timeout_s=timeout_s,
            post_submit_auto_dismiss_s=auto_dismiss_s,
            close_timeout_s=close_timeout,
            poll_s=interval,
            click_timeout_ms=click_ms,
            clock=timer,
            sleep=waiter,
            should_cancel=should_cancel,
        )
    except _QuizCancelled:
        # R-03：停止/暂停打断弹题处理 — 立刻给出 CANCELLED 结论（调用方不归档、不转人工）
        LOGGER.info("弹题自动处理被停止/暂停指令中断（不计失败）")
        result = QuizResult(
            status=QuizStatus.CANCELLED,
            reason="弹题处理被停止/暂停指令中断（不是作答失败）",
            quiz=quiz,
        )
    except Exception as err:  # noqa: BLE001 - 作答异常必须变成结论，不能炸掉播放循环
        LOGGER.warning("弹题自动处理出现未分类异常（转人工）：%s", err)
        result = QuizResult(
            status=QuizStatus.ERROR,
            reason=f"弹题自动处理异常：{type(err).__name__}: {err}",
            quiz=quiz,
        )
    dump_path: Path | None = None
    if (
        not result.ok
        and result.status is not QuizStatus.CANCELLED
        and dump_dir is not None
    ):
        try:
            # T24：把作答结论与选中态读数写进 dump meta 的 note（info 字段，方便下次真机回溯）
            dump = await capture_quiz(
                page,
                dump_dir,
                note=f"自动作答结论：{result.status.value} —— {result.reason}"[:500],
            )
        except Exception as err:  # noqa: BLE001 - 采集失败不影响播放（只少一份证据）
            LOGGER.warning("弹题 DOM 采集失败（忽略）：%s", err)
        else:
            dump_path = dump.out_dir
            LOGGER.info("弹题 DOM 已落盘：%s（下次真机把该目录发回即可定选择器）", dump_path)
    return replace(
        result,
        elapsed_s=max(0.0, timer() - started),
        dump_dir=dump_path or result.dump_dir,
    )

# ---------------------------------------------------------------------------
# DOM 采集（第一次遇到弹题时最重要的一步）
# ---------------------------------------------------------------------------


def default_quiz_dump_root() -> Path:
    """默认采集根目录：仓库根下的 _诊断（与 tools/* 的 --out 默认值同源）。"""
    return REPO_ROOT / QUIZ_DUMP_DIRNAME


def new_quiz_dump_dir(
    root: str | Path | None = None,
    *,
    now: datetime | None = None,
) -> Path:
    """生成 _诊断/quiz-<时间戳> 目录（不创建；同名已存在时追加 -2、-3 避免覆盖）。"""
    base = Path(root) if root is not None else default_quiz_dump_root()
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    target = base / f"quiz-{stamp}"
    suffix = 2
    while target.exists():
        target = base / f"quiz-{stamp}-{suffix}"
        suffix += 1
    return target


def _read_url(page: object) -> str:
    """读页面 URL（异常时返回空串，不打断采集）。"""
    try:
        return str(getattr(page, "url", "") or "").strip()
    except Exception:  # noqa: BLE001 - 采集要尽力而为
        return ""


async def count_quiz_selector_hits(
    page: object,
    selectors: Sequence[str] | None = None,
) -> tuple[dict[str, int], list[str]]:
    """统计候选选择器命中数：(命中数, 警告列表)；失败记 -1（要能看出哪些没命中）。"""
    hits: dict[str, int] = {}
    warnings: list[str] = []
    factory = getattr(page, "locator", None)
    if factory is None:
        return hits, ["页面对象不支持 locator，跳过选择器命中统计"]
    for selector in selectors if selectors is not None else QUIZ_DIAGNOSTIC_SELECTORS:
        try:
            locator = factory(selector)
            hits[selector] = int(await _maybe_await(locator.count()))
        except Exception as err:  # noqa: BLE001 - 单个选择器坏了不影响整包
            hits[selector] = -1
            warnings.append(f"统计选择器 {selector} 失败：{type(err).__name__}: {err}")
    return hits, warnings


def _strip_lumina_marks(html: str) -> str:
    """去掉探针打在本模块节点上的 ``data-lumina-quiz*`` 标记（dump 里只留平台原始 DOM）。"""
    return _LUMINA_MARK_ATTR_RE.sub("", html or "")


async def capture_quiz(
    page: QuizPage,
    out_dir: str | Path | None = None,
    *,
    note: str = "",
) -> QuizDump:
    """把当前弹题落成 quiz.html + quiz.png + meta.json + visible-text.txt（脱敏）。

    真机第一次遇到弹题时调用：拿到真实 DOM 片段之后才能定选择器（spec 的 .topic-title
    在真机 0 命中，就是没先采 DOM 的代价）。产物不含 cookie / 账号，可以安全外发；
    本模块自己打的 ``data-lumina-quiz*`` 标记会被剥掉，dump 里只留平台原始 DOM。

    Args:
        page: 播放页（Playwright Page 或同构假对象）。
        out_dir: 输出目录（默认 _诊断/quiz-<时间戳>；不存在会创建）。
        note: 备注（写进 meta；调用方保证不含凭证）。
    """
    target = Path(out_dir) if out_dir is not None else new_quiz_dump_dir()
    target.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    quiz = await detect_quiz(page)
    html = _strip_lumina_marks(quiz.container_html) if quiz is not None else ""
    if not html:
        raw_html = await _call_optional(page, "content")
        if isinstance(raw_html, str):
            html = _strip_lumina_marks(raw_html)
            warnings.append(
                "探针没有拿到弹层 outerHTML，退回整页 HTML（先看 meta 的 selector_hits）"
            )
    if not html:
        html = "<!-- 没有抓到任何 HTML（页面已关闭 / 弹层已消失） -->"
        warnings.append("页面没有任何 HTML 可取")
    html_path = target / "quiz.html"
    html_path.write_text(
        strip_scripts_from_html(html)[:QUIZ_DUMP_HTML_LIMIT],
        encoding="utf-8",
    )

    screenshot_path = await _capture_screenshot(page, target / "quiz.png", warnings)
    visible_text = quiz.visible_text if quiz is not None else ""
    if not visible_text:
        fallback = await _call_optional(page, "evaluate", QUIZ_BODY_TEXT_JS)
        if isinstance(fallback, str):
            visible_text = fallback[:QUIZ_DUMP_TEXT_LIMIT]
        else:
            warnings.append("读不到可见文本")
    visible_text_path = target / "visible-text.txt"
    visible_text_path.write_text(
        visible_text or "（没有读到可见文本）",
        encoding="utf-8",
    )

    hits, hit_warnings = await count_quiz_selector_hits(page)
    warnings.extend(hit_warnings)
    # T21：内容就绪 + 容器内计数（严格限定容器；整页命中数看 selector_hits，别混用）
    counts = await container_content_counts(page, quiz) if quiz is not None else None
    content_ready = _counts_ready(counts) or bool(quiz is not None and quiz.content_ready)
    if quiz is not None and not content_ready:
        warnings.append(
            "内容未就绪（容器内 .ques .item / .options .option 都是 0）："
            "题目内容是异步加载的，下次先等 quiz_ready_wait_s 再解析"
        )
    meta: dict[str, Any] = {
        "schema": QUIZ_SCHEMA,
        "captured_at": datetime.now(UTC).isoformat(),
        "note": note,
        "url": redact_url(_read_url(page)),
        "kind": quiz.kind.value if quiz is not None else None,
        "is_ai_practice": quiz.is_ai_practice if quiz is not None else None,
        "ai_title": quiz.ai_title if quiz is not None else None,
        "question": quiz.question if quiz is not None else None,
        "type_prefix": quiz.type_prefix if quiz is not None else None,
        "options": [
            {
                "index": option.index,
                "text": option.text,
                "checked": option.checked,
                "disabled": option.disabled,
            }
            for option in (quiz.options if quiz is not None else ())
        ],
        "matched_selector": quiz.matched_selector if quiz is not None else None,
        "evidence": quiz.evidence if quiz is not None else None,
        "has_submit": quiz.has_submit if quiz is not None else None,
        "submit_text": quiz.submit_text if quiz is not None else None,
        "submit_disabled": quiz.submit_disabled if quiz is not None else None,
        # T26：提交后留在反馈页时的平台判题反馈（统计规则作答准确率用；答对自动关时为空）。
        "feedback_text": quiz.feedback_text if quiz is not None else None,
        "correct_answer": quiz.correct_answer if quiz is not None else None,
        "has_close": quiz.has_close if quiz is not None else None,
        "container_class": quiz.container_class if quiz is not None else None,
        "content_ready": content_ready if quiz is not None else None,
        "container_counts": (
            {
                "items": counts[0] if counts is not None else None,
                "options": counts[1] if counts is not None else None,
            }
            if quiz is not None
            else None
        ),
        "ready_wait_s": QUIZ_READY_WAIT_S,
        "selector_hits": hits,
        "files": {
            "html": html_path.name,
            "screenshot": screenshot_path.name if screenshot_path is not None else None,
            "visible_text": visible_text_path.name,
        },
        "warnings": warnings,
    }
    meta_path = target / "meta.json"
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return QuizDump(
        out_dir=target,
        html_path=html_path,
        screenshot_path=screenshot_path,
        meta_path=meta_path,
        visible_text_path=visible_text_path,
        selector_hits=hits,
        warnings=tuple(warnings),
    )


async def _call_optional(
    page: object, name: str, *args: object, **kwargs: object
) -> object | None:
    """调用页面上的可选方法（不存在 / 抛错都返回 None），保持采集尽力而为。"""
    method = getattr(page, name, None)
    if method is None:
        return None
    try:
        return await _maybe_await(method(*args, **kwargs))
    except Exception:  # noqa: BLE001 - 采集失败只记 warning，不中断
        return None


async def _capture_screenshot(
    page: object,
    path: Path,
    warnings: list[str],
) -> Path | None:
    """整页截图；页面不支持 / 截图失败只记 warning（截图不是采集的硬前提）。"""
    method = getattr(page, "screenshot", None)
    if method is None:
        warnings.append("页面对象不支持 screenshot，跳过截图")
        return None
    try:
        await _maybe_await(method(path=str(path), full_page=True))
    except Exception as err:  # noqa: BLE001
        warnings.append(f"截图失败：{type(err).__name__}: {err}")
        return None
    return path if path.exists() else None
