"""课中弹题（quiz）：检测 → DOM 采集 → 规则作答 → 人工兜底（T17，需求 D3/D4/D5）。

真机现状（2026-12-16，改选择器前先读这段）：

* spec（_方案/spec/overlays.yaml）只给了两个弹题配方：QUESTION_STUDYWISDOM（.topic-title）
  与 QUESTION_LEGACY（.el-scrollbar__view / .topic-item）。其中 .topic-title 在真机 0 命中
  （2026-12-16 用户跑课：弹题确实出现，但按 spec 选择器抓不到），所以下面每一个候选选择器
  都标了「待真机验证」——不要因为某条看着像就把它当真。
* 因此第一次遇到弹题时的第一优先级是「存 DOM」（capture_quiz）：拿到真实片段之后再定选择器；
  在此之前硬编码任何一个选择器，都会重犯这次「0 命中」的错。
* 反爬（overlays.yaml 2026-12-16 的 anti_bot_click 段）：element.click()（DOM 合成事件，
  isTrusted=false）会触发平台校验（点不动、整页被踢回门户）。本模块所有点击都走
  Playwright locator.click()（CDP 真实鼠标事件），不要改成 evaluate 里的 .click()。

设计约束：

* 所有等待都有上限（D3）：等弹层消失 QUIZ_DISMISS_TIMEOUT_S（10s）、轮询 QUIZ_POLL_S
  （0.5s）、单次点击 QUIZ_CLICK_TIMEOUT_MS（3s）；
* 不静默失败：任何一步失败都返回带人话原因的 QuizResult，由上层决定续播还是
  发 human.required 转人工（D5）；
* 解析不到选项 → NEED_HUMAN，绝不「随便点一个」然后假装成功（上游随机点前两个选项，
  正确率不可控，见 overlays.yaml QUESTION_LEGACY 的 known_issue）。

首次命中自动落盘的目录（供之后定选择器）::

    _诊断/quiz-20261216-081530/
      quiz.html         弹层 outerHTML（去 script / 行内 on* 事件，截断 200k 字符）
      quiz.png          整页截图（截不到只记 warning，不让落盘失败）
      meta.json         命中选择器、题干/选项快照、候选选择器命中数、URL（脱敏）
      visible-text.txt  弹层可见文本（定选择器时最有用的一份证据）

下次真机再遇到弹题：把整个 _诊断/quiz-<时间戳>/ 目录发回来即可（里面不含 cookie / 账号）。

模块边界：本模块只认「页面 + 弹题信息」，不认识课型/适配器。
core.platform.adapters.wisdom 用 QUIZ_CANDIDATE_SELECTORS 与 detect_quiz 补弹题识别；
core.playback.lesson_runner 用 answer_quiz / capture_quiz 做接线。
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
    "QUIZ_CANDIDATE_SELECTORS",
    "QUIZ_CLICK_TIMEOUT_MS",
    "QUIZ_CONTAINER_SELECTOR",
    "QUIZ_CONTAINER_SELECTORS",
    "QUIZ_DISMISS_TIMEOUT_S",
    "QUIZ_DUMP_DIRNAME",
    "QUIZ_POLL_S",
    "QUIZ_PROBE_JS",
    "QUIZ_RELAXED_SELECTORS",
    "QUIZ_SUBMIT_SELECTOR",
    "QUIZ_SUBMIT_TEXTS",
    "QUIZ_TOPIC_TITLE_SELECTOR",
    "QuizDump",
    "QuizInfo",
    "QuizKind",
    "QuizOption",
    "QuizPage",
    "QuizResult",
    "QuizStatus",
    "TRUE_TEXTS",
    "answer_quiz",
    "capture_quiz",
    "count_quiz_selector_hits",
    "default_quiz_dump_root",
    "detect_quiz",
    "new_quiz_dump_dir",
    "option_selector",
    "parse_quiz_probe",
    "select_rule_targets",
]

LOGGER = logging.getLogger(__name__)

#: 时间源：单调秒（测试注入虚拟时钟）。
ClockFn = Callable[[], float]
#: 等待函数（测试注入「立刻返回 + 快进虚拟时钟」的实现）。
SleepFn = Callable[[float], Awaitable[None]]


def _default_clock() -> float:
    return time.monotonic()


async def _default_sleep(delay: float) -> None:
    await asyncio.sleep(delay)


async def _maybe_await(value: object) -> object:
    """同步/异步返回值都接受（Playwright 全是 async，假页常是 sync）。"""
    if inspect.isawaitable(value):
        return await value
    return value

# ---------------------------------------------------------------------------
# 选择器与标记属性（全部待真机验证）
#
# 约定：探针在命中的元素上打 data-lumina-quiz* 标记属性，后续点击/复核只用标记选择器，
# 不再猜一次 DOM 结构（同一次作答里 DOM 结构不变，标记就是稳定句柄）。
# ---------------------------------------------------------------------------

#: 弹层标记属性（容器 / 选项 / 提交按钮）。
QUIZ_MARK_ATTRIBUTE: Final = "data-lumina-quiz"
QUIZ_OPTION_ATTRIBUTE: Final = "data-lumina-quiz-option"
QUIZ_SUBMIT_ATTRIBUTE: Final = "data-lumina-quiz-submit"

#: 探针标记后的容器选择器（点选/复核/采集共用）。
QUIZ_CONTAINER_SELECTOR: Final = f"[{QUIZ_MARK_ATTRIBUTE}='1']"
#: 探针标记后的提交按钮选择器。
QUIZ_SUBMIT_SELECTOR: Final = f"[{QUIZ_SUBMIT_ATTRIBUTE}='1']"

#: spec 里唯一的弹题选择器（overlays.yaml QUESTION_STUDYWISDOM）：**真机 0 命中**
#: （2026-12-16 实测），保留它只是为了「平台回滚到老结构时还能命中」，不要指望它。
QUIZ_TOPIC_TITLE_SELECTOR: Final = ".topic-title"

#: 候选弹层标记选择器（顺序即优先级；全部待真机验证）。
#: 这些是「弹层里一定会有的标题/题目节点」，容器由探针向上找（同一次 evaluate 内完成）。
QUIZ_CANDIDATE_SELECTORS: Final[tuple[str, ...]] = (
    QUIZ_TOPIC_TITLE_SELECTOR,  # overlays.yaml QUESTION_STUDYWISDOM；真机 0 命中，待复核
    ".question-title",  # 待真机验证
    ".subject-title",  # 待真机验证
    ".quiz-title",  # 待真机验证
    ".topic-item",  # overlays.yaml QUESTION_LEGACY 的选项节点；待真机验证
    ".el-dialog",  # 旧版弹题在 Element UI 对话框里；待真机验证
)

#: 通用弹层容器（aria-modal / Element UI 遮罩 / 通用 modal 类名）。
#: 命中后仍要求「里面有表单元件或选项」，否则不算弹题。
QUIZ_CONTAINER_SELECTORS: Final[tuple[str, ...]] = (
    "[aria-modal='true']",
    "[role='dialog']",
    ".el-overlay-dialog .el-dialog",
    ".el-message-box",
    ".el-dialog",
    "[class*='modal']",
    "[class*='dialog']",
    "[class*='popup']",
)

#: 放宽匹配：class 里带这些关键字的元素也算候选（真机 class 名未知，这是兜底主力）。
QUIZ_RELAXED_SELECTORS: Final[tuple[str, ...]] = (
    "[class*='quiz']",
    "[class*='question']",
    "[class*='topic']",
    "[class*='answer']",
    "[class*='subject']",
    "[class*='exam']",
    "[class*='exercise']",
)

#: 提交按钮文本（按文案匹配，不依赖 class）。
QUIZ_SUBMIT_TEXTS: Final[tuple[str, ...]] = (
    "提交",
    "确定",
    "交卷",
    "提交答案",
    "确认提交",
    "保存",
)

#: 判断题的「对/错」类文案（探针用它判题型）。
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

#: 采集时要统计命中数的选择器（候选 + 放宽 + 容器 + 常见表单元件）。
QUIZ_DIAGNOSTIC_SELECTORS: Final[tuple[str, ...]] = (
    *QUIZ_CANDIDATE_SELECTORS,
    *QUIZ_RELAXED_SELECTORS,
    *QUIZ_CONTAINER_SELECTORS,
    "input[type='radio']",
    "input[type='checkbox']",
    ".el-radio",
    ".el-checkbox",
    "[class*='option']",
    "button",
    ".el-button",
)

#: 等弹层消失的上限（秒，需求 D3；上游这里是无限等待）。
QUIZ_DISMISS_TIMEOUT_S: Final = 10.0
#: 轮询间隔（秒）。
QUIZ_POLL_S: Final = 0.5
#: 单次点击上限（毫秒，需求 D3：所有交互都要显式上限）。
QUIZ_CLICK_TIMEOUT_MS: Final = 3_000
#: 没有提交按钮时，等「平台自己收题」的上限（秒，避免白等满 10s）。
QUIZ_AUTOSUBMIT_WAIT_S: Final = 2.0
#: 单个选项的点选重试次数（第一次没变成选中才重试一次）。
QUIZ_CLICK_ATTEMPTS: Final = 2

#: 采集产物：仓库根下的 _诊断 目录（与 tools/* 的 --out 默认值同源）。
QUIZ_DUMP_DIRNAME: Final = "_诊断"
REPO_ROOT: Final = Path(__file__).resolve().parents[2]
#: 采集产物 schema（meta.json 的判别字段，方便以后脚本按版本解析）。
QUIZ_SCHEMA: Final = "lumina.quiz/1"
#: 落盘 HTML 截断长度（真机整页 5.7MB，弹层片段一般几十 KB，留足余量）。
QUIZ_DUMP_HTML_LIMIT: Final = 200_000
#: 可见文本截断长度。
QUIZ_DUMP_TEXT_LIMIT: Final = 8_000

#: 选项文案前缀（A. / 1、 / (1) 之类），判题型 / 挑「正确」前先剥掉。
_OPTION_LABEL_PREFIX_RE: Final = re.compile(r"^\s*(?:[A-Za-z]|\d{1,2}|[ivx]{1,4})\s*[.、．:：)）]\s*")


# ---------------------------------------------------------------------------
# 探针脚本：一次 evaluate 内完成「找弹层 → 找选项 → 找提交按钮 → 打标记 → 返回快照」
#
# 为什么全塞在一个脚本里：真机页面 DOM 很大（整页 5.7MB），逐条 round-trip 既慢又容易在两次
# 调用之间被平台重绘改掉结构；一次拿全 + 打标记，后面点选只认标记属性。
# ---------------------------------------------------------------------------

#: 返回 dict；found=false 表示页面上没有课中弹题。
#: 入参：[候选选择器, 容器选择器, 放宽选择器, 提交文案, 判断题文案]。
QUIZ_PROBE_JS: Final = r"""
([candidates, containers, relaxed, submitTexts, judgeTexts]) => {
  const MARK = 'data-lumina-quiz';
  const OPTION_MARK = 'data-lumina-quiz-option';
  const SUBMIT_MARK = 'data-lumina-quiz-submit';
  const TEXT_LIMIT = 4000;
  const HTML_LIMIT = 200000;
  const OPTION_LIMIT = 40;
  const NODE_LIMIT = 30;
  const LOOKUP_DEPTH = 8;
  const CHECKED_TOKENS = ['checked', 'selected', 'is-checked', 'is-selected', 'current'];
  const QUIZ_HINT_WORDS = ['题', '题干', '选项', '答案', '判断', '正确', '错误', '作答'];
  const TITLE_SELECTORS = [
    '.topic-title', '.question-title', '.subject-title', '.quiz-title',
    "[class*='question-title']", "[class*='subject']", "[class*='stem']", "[class*='title']",
  ];

  for (const attr of [MARK, OPTION_MARK, SUBMIT_MARK]) {
    document.querySelectorAll('[' + attr + ']').forEach((el) => el.removeAttribute(attr));
  }

  const clean = (value) => String(value === undefined || value === null ? '' : value)
    .replace(/\s+/g, ' ')
    .trim();
  const textOf = (el) => (el ? clean(el.innerText === undefined ? el.textContent : el.innerText) : '');
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1 || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (!style) return false;
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    if (Number(style.opacity || '1') < 0.05) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    return rect.bottom > 0 && rect.top < window.innerHeight
      && rect.right > 0 && rect.left < window.innerWidth;
  };
  const tokensOf = (el) => clean(el && el.getAttribute ? el.getAttribute('class') : '')
    .toLowerCase().split(' ').filter(Boolean);
  const hasToken = (el, words) => tokensOf(el).some(
    (token) => words.some((word) => token.indexOf(word) >= 0),
  );
  const isButtonish = (el) => {
    const tag = String(el.tagName || '').toLowerCase();
    if (tag === 'button' || tag === 'a') return true;
    if (el.getAttribute && el.getAttribute('role') === 'button') return true;
    return hasToken(el, ['btn', 'button', 'submit', 'confirm']);
  };
  const optionChecked = (node, input) => {
    if (input && input.checked === true) return true;
    if (node.getAttribute && node.getAttribute('aria-checked') === 'true') return true;
    if (input && input.getAttribute && input.getAttribute('aria-checked') === 'true') return true;
    return tokensOf(node).some((token) => CHECKED_TOKENS.indexOf(token) >= 0);
  };
  const findSubmit = (root) => {
    if (!root || !root.querySelectorAll) return null;
    const nodes = Array.from(root.querySelectorAll(
      "button, [role='button'], .el-button, input[type='submit'], [class*='submit'], [class*='confirm'], a",
    ));
    for (const node of nodes) {
      if (!isVisible(node)) continue;
      const label = clean(node.value ? node.value : textOf(node));
      if (!label || label.length > 12) continue;
      if (!submitTexts.some((word) => label.indexOf(word) >= 0 || word.indexOf(label) >= 0)) continue;
      return node;
    }
    return null;
  };
  const inputEntries = (root) => {
    const entries = [];
    const seen = new Set();
    const inputs = Array.from(root.querySelectorAll("input[type='radio'], input[type='checkbox']"));
    for (const input of inputs) {
      let node = input.closest('label');
      if (!node) node = input.closest(
        "[class*='radio'], [class*='checkbox'], [class*='option'], [class*='item'], [class*='answer']",
      );
      if (!node) node = input.parentElement;
      if (!node || seen.has(node)) continue;
      if (isButtonish(node) || !isVisible(node)) continue;
      const label = textOf(node);
      if (!label) continue;
      seen.add(node);
      entries.push({ node: node, input: input });
    }
    return entries;
  };
  const looseEntries = (root) => {
    const entries = [];
    const seen = new Set();
    const nodes = Array.from(root.querySelectorAll(
      "[class*='option'], [class*='answer-item'], [class*='topic-item'], [class*='choice'], li, .item",
    ));
    for (const node of nodes) {
      if (seen.has(node) || !isVisible(node)) continue;
      if (node.querySelector("input[type='radio'], input[type='checkbox']")) continue;
      if (isButtonish(node)) continue;
      const label = textOf(node);
      if (!label || label.length > 200) continue;
      seen.add(node);
      entries.push({ node: node, input: null });
    }
    return entries;
  };
  const removeNested = (entries) => entries.filter(
    (entry) => !entries.some((other) => other !== entry && other.node.contains(entry.node)),
  );
  const entriesOf = (root) => {
    const inputs = inputEntries(root);
    const picked = inputs.length > 0 ? inputs : looseEntries(root);
    return removeNested(picked).slice(0, OPTION_LIMIT);
  };
  const looksLikeQuiz = (root) => {
    if (!root || !root.querySelectorAll) return false;
    // 强证据：有 radio/checkbox（弹题几乎一定用原生单选/多选）
    if (root.querySelector("input[type='radio'], input[type='checkbox']")) return true;
    // 弱证据要更严：class 像选项的 >= 2 个，且「文案像题目」或「有提交按钮」；
    // 普通 Element 对话框（学前必读/课程提醒）不该被误判成弹题，否则会乱点页面。
    const strong = root.querySelectorAll(
      "[class*='option'], [class*='answer'], [class*='topic-item'], [class*='choice']",
    );
    const body = textOf(root);
    const hinted = QUIZ_HINT_WORDS.some((word) => body.indexOf(word) >= 0);
    if (strong.length >= 2) return hinted || findSubmit(root) !== null;
    // 完全靠 <li> 的弹题：必须同时有「题目文案 + 提交按钮」，否则宁可漏判交人工
    return hinted && findSubmit(root) !== null && root.querySelectorAll('li').length >= 2;
  };
  const liftContainer = (el) => {
    let node = el;
    for (let depth = 0; depth < LOOKUP_DEPTH && node && node !== document.body; depth += 1) {
      if (node.nodeType === 1 && looksLikeQuiz(node)) return node;
      node = node.parentElement;
    }
    return null;
  };

  let container = null;
  let matched = null;
  let evidence = '';
  const trySelector = (selectors, kind) => {
    if (container) return;
    for (const selector of selectors) {
      let nodes;
      try { nodes = Array.from(document.querySelectorAll(selector)); } catch (err) { continue; }
      for (const node of nodes.slice(0, NODE_LIMIT)) {
        if (!isVisible(node)) continue;
        const found = liftContainer(node);
        if (!found) continue;
        container = found;
        matched = selector;
        evidence = kind;
        return;
      }
    }
  };
  trySelector(candidates, 'candidate-selector');
  trySelector(relaxed, 'relaxed-keyword');
  trySelector(containers, 'modal-container');
  if (!container) return { found: false };

  const entries = entriesOf(container);
  const submit = findSubmit(container);
  if (submit) submit.setAttribute(SUBMIT_MARK, '1');
  const options = entries.map((entry, index) => {
    entry.node.setAttribute(OPTION_MARK, String(index));
    return {
      index: index,
      text: textOf(entry.node).slice(0, 200),
      checked: optionChecked(entry.node, entry.input),
      disabled: Boolean(
        (entry.input && entry.input.disabled)
          || (entry.node.getAttribute && entry.node.getAttribute('aria-disabled') === 'true'),
      ),
    };
  });
  const hasCheckbox = entries.some((entry) => entry.input && entry.input.type === 'checkbox');
  const hasRadio = entries.some((entry) => entry.input && entry.input.type === 'radio');
  const normalized = options.map(
    (option) => option.text.replace(/^[A-Za-z0-9]+[.、．:：)）]?\s*/, '').toLowerCase(),
  );
  const judgeOnly = normalized.length > 0 && normalized.every(
    (label) => judgeTexts.some((word) => label === word || label.indexOf(word) === 0),
  );
  let kind = 'unknown';
  if (hasCheckbox) kind = 'multiple';
  else if (hasRadio) kind = 'single';
  else if (judgeOnly) kind = 'judge';
  let question = null;
  for (const selector of TITLE_SELECTORS) {
    let node = null;
    try { node = container.querySelector(selector); } catch (err) { node = null; }
    if (!node || !isVisible(node)) continue;
    const label = textOf(node);
    if (!label) continue;
    question = label.slice(0, 500);
    break;
  }
  if (!question) {
    const lines = String(container.innerText || '')
      .split('\n').map((line) => clean(line)).filter(Boolean);
    if (lines.length > 0 && lines[0].length <= 500) question = lines[0];
  }
  container.setAttribute(MARK, '1');
  return {
    schema: 'lumina.quiz-probe/1',
    found: true,
    matched_selector: matched,
    evidence: evidence,
    kind: kind,
    question: question,
    options: options,
    has_submit: Boolean(submit),
    submit_text: submit ? textOf(submit).slice(0, 40) : null,
    container_selector: '[' + MARK + "='1']",
    container_class: String(container.getAttribute('class') || '').slice(0, 200),
    container_html: String(container.outerHTML || '').slice(0, HTML_LIMIT),
    visible_text: String(container.innerText || '').slice(0, TEXT_LIMIT),
  };
}
"""

#: 没有弹层时兜底取整页可见文本（采集用；页面可能已经变了）。
QUIZ_BODY_TEXT_JS: Final = r"""
() => {
  if (!document.body) return '';
  return String(document.body.innerText || '').slice(0, 8000);
}
"""
# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


class QuizKind(StrEnum):
    """题型（决定规则作答策略：单选点第一个 / 多选全选 / 判断题选「正确」）。"""

    SINGLE = "single"
    MULTIPLE = "multiple"
    JUDGE = "judge"
    #: 结构认不出来（没有 radio/checkbox、文案也不像判断题）：只敢在有提交按钮时点第一个。
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class QuizOption:
    """一个可点选项（index 是探针打的标记序号，点选时用它定位）。"""

    index: int
    text: str
    checked: bool = False
    disabled: bool = False


@dataclass(frozen=True, slots=True)
class QuizInfo:
    """一次弹题探测的快照（题干 / 选项 / 提交按钮 / 命中证据）。"""

    kind: QuizKind = QuizKind.UNKNOWN
    options: tuple[QuizOption, ...] = ()
    question: str | None = None
    matched_selector: str | None = None
    evidence: str = ""
    has_submit: bool = False
    submit_text: str | None = None
    container_selector: str = QUIZ_CONTAINER_SELECTOR
    container_class: str = ""
    container_html: str = ""
    visible_text: str = ""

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
    """一次作答的结论（每个非 answered 都是「要人工」的细分原因）。"""

    ANSWERED = "answered"
    #: 解析不到选项 / 策略不可用 / 结构不可信：直接交人工，不再尝试。
    NEED_HUMAN = "need_human"
    #: 点了但没变成选中状态（平台没接收这次点击）。
    CLICK_FAILED = "click_failed"
    #: 找不到提交按钮，或点了提交但失败。
    SUBMIT_FAILED = "submit_failed"
    #: 已作答并提交，但弹层在上限内没有消失（提交可能被校验拦下）。
    NOT_DISMISSED = "not_dismissed"
    #: 作答过程中的未分类异常（不抛给播放循环）。
    ERROR = "error"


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
        """是否已自动作答成功（唯一成功态是 ANSWERED）。"""
        return self.status is QuizStatus.ANSWERED

    @property
    def needs_human(self) -> bool:
        """是否要转人工（非答案即人工，不再细分给上层）。"""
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
# 纯函数层：探针结果解析 + 规则作答目标选择（单测直接喂 dict/QuizInfo，不碰页面）
# ---------------------------------------------------------------------------


def _collapse_text(raw: object) -> str | None:
    """压空白去首尾；空串按「读不到」处理（返回 None，不返回空串）。"""
    if raw is None:
        return None
    text = " ".join(str(raw).split())
    return text or None


def _coerce_kind(raw: object) -> QuizKind:
    """只接受已知题型；乱值 / None 一律归 UNKNOWN（不臆造题型）。"""
    try:
        return QuizKind(str(raw).strip().lower())
    except (TypeError, ValueError):
        return QuizKind.UNKNOWN


def _option_label(text: str) -> str:
    """选项文案归一：剥掉 A. / 1、 / (1) 前缀 + 压空白 + casefold（判题型/挑正确用）。"""
    return _OPTION_LABEL_PREFIX_RE.sub("", _collapse_text(text) or "").casefold()


def parse_quiz_probe(raw: object) -> QuizInfo | None:
    """把探针返回值解析成 QuizInfo；found 不是真值一律返回 None。

    容错口径与 wisdom 的 build_catalog 一致：单个字段坏了就丢这个字段/选项，
    不因为一个坏选项把整道题判成「没弹题」（那会静默漏掉需要人工的题）。
    """
    if not isinstance(raw, Mapping) or not raw.get("found"):
        return None
    options: list[QuizOption] = []
    raw_options = raw.get("options")
    if isinstance(raw_options, Sequence) and not isinstance(raw_options, (str, bytes)):
        for position, item in enumerate(raw_options):
            if not isinstance(item, Mapping):
                continue
            text = _collapse_text(item.get("text"))
            if text is None:
                continue
            index = item.get("index")
            options.append(
                QuizOption(
                    index=index if isinstance(index, int) and not isinstance(index, bool) else position,
                    text=text,
                    checked=bool(item.get("checked")),
                    disabled=bool(item.get("disabled")),
                )
            )
    return QuizInfo(
        kind=_coerce_kind(raw.get("kind")),
        options=tuple(options),
        question=_collapse_text(raw.get("question")),
        matched_selector=_collapse_text(raw.get("matched_selector")),
        evidence=_collapse_text(raw.get("evidence")) or "",
        has_submit=bool(raw.get("has_submit")),
        submit_text=_collapse_text(raw.get("submit_text")),
        container_selector=_collapse_text(raw.get("container_selector"))
        or QUIZ_CONTAINER_SELECTOR,
        container_class=_collapse_text(raw.get("container_class")) or "",
        container_html=str(raw.get("container_html") or ""),
        visible_text=str(raw.get("visible_text") or ""),
    )


def select_rule_targets(quiz: QuizInfo) -> tuple[int, ...]:
    """规则策略选哪些选项：单选/未知 → 第一个可见选项；多选 → 全选；判断 → 「正确」。"""

    enabled = tuple(option for option in quiz.options if not option.disabled)
    if not enabled:
        return ()
    if quiz.kind is QuizKind.MULTIPLE:
        return tuple(option.index for option in enabled)
    if quiz.kind is QuizKind.JUDGE:
        for option in enabled:
            label = _option_label(option.text)
            if any(label == word or label.startswith(word) for word in TRUE_TEXTS):
                return (option.index,)
    return (enabled[0].index,)


def option_selector(index: int) -> str:
    """某个选项的稳定选择器（探针在选项上打的标记属性）。"""
    return f"[{QUIZ_OPTION_ATTRIBUTE}='{int(index)}']"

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


async def detect_quiz(page: QuizPage) -> QuizInfo | None:
    """探测课中弹题；没有弹题 / 页面不支持 / 探针抛错都返回 None。

    探针是「只读 + 打标记」：不会点击、不会提交，可以安全地在每个播放轮询周期调用。
    解析失败（页面还是老结构、DOM 被平台重绘）时返回 None，由播放层按普通干扰处理。
    """
    evaluator = getattr(page, "evaluate", None)
    if evaluator is None:
        return None
    try:
        raw = await _maybe_await(
            evaluator(
                QUIZ_PROBE_JS,
                [
                    list(QUIZ_CANDIDATE_SELECTORS),
                    list(QUIZ_CONTAINER_SELECTORS),
                    list(QUIZ_RELAXED_SELECTORS),
                    list(QUIZ_SUBMIT_TEXTS),
                    list(JUDGE_TEXTS),
                ],
            )
        )
    except Exception as err:  # noqa: BLE001 - 探测失败按「没有弹题」降级，由停滞/干扰上限兜底
        LOGGER.debug("弹题探测失败（按无弹题继续）：%s", err)
        return None
    return parse_quiz_probe(raw)


# ---------------------------------------------------------------------------
# 规则作答
# ---------------------------------------------------------------------------


async def _click_marked(page: QuizPage, selector: str, *, timeout_ms: int, label: str) -> str | None:
    """点探针标记过的元素；成功返回 None，失败返回人话原因（不抛异常）。

    走 locator.click()（CDP 真实鼠标事件，isTrusted=true）；不要改成 evaluate 里的
    .click()——那会触发平台的点击校验（见模块 docstring 的反爬说明）。
    """
    try:
        locator = page.locator(selector)
        count = int(await _maybe_await(locator.count()))
        if count <= 0:
            return f"页面上找不到{label}（{selector}），弹层可能已被平台重绘"
        await _maybe_await(locator.first.click(timeout=timeout_ms))
    except Exception as err:  # noqa: BLE001 - 点不动是常见失败，按结论返回而不是抛出
        return f"点击{label}失败：{type(err).__name__}: {err}"
    return None


def _option_at(quiz: QuizInfo, index: int) -> QuizOption | None:
    """按标记序号取选项（找不到返回 None，调用方自己兜文案）。"""
    return next((option for option in quiz.options if option.index == index), None)


def _option_checked(quiz: QuizInfo, index: int, text: str) -> bool:
    """复核某个选项是否真的变成选中态（按标记序号或归一文案匹配）。"""
    target = _option_label(text)
    for option in quiz.options:
        if not option.checked:
            continue
        if option.index == index or (target and _option_label(option.text) == target):
            return True
    return False


async def _quiz_container_gone(page: QuizPage) -> bool:
    """弹层容器标记是否已从 DOM 消失（探针读不到时的第二重判据，避免假成功）。

    探针在命中的容器上打过 QUIZ_CONTAINER_SELECTOR 标记，所以「标记节点 0 个」
    是比「探针返回 found=false」更接近真相的信号：探针 evaluate 抛错时也会返回 None，
    那时容器可能还在（平台把页面切了一下），不能当成功。
    """
    try:
        locator = page.locator(QUIZ_CONTAINER_SELECTOR)
        return int(await _maybe_await(locator.count())) <= 0
    except Exception:  # noqa: BLE001 - 页面不支持 locator 时退回探针结论
        return True


async def _wait_quiz_gone(
    page: QuizPage,
    *,
    timeout_s: float,
    poll_s: float,
    clock: ClockFn,
    sleep: SleepFn,
) -> bool:
    """限时等弹层消失（探针 + 容器标记双重判据；上限 timeout_s，绝不无限等）。"""
    deadline = clock() + timeout_s
    while True:
        if await detect_quiz(page) is None and await _quiz_container_gone(page):
            return True
        remaining = deadline - clock()
        if remaining <= 0.0:
            return False
        await sleep(min(poll_s if poll_s > 0.0 else remaining, remaining))


def _strategy_rejection(strategy: str | None, quiz: QuizInfo) -> str | None:
    """规则策略的前置拒绝条件；返回 None 表示可以自动作答。"""
    if strategy is None:
        return "没有指定作答策略（strategy=None），直接转人工"
    if strategy == "ai":
        return "AI 作答策略未接入（本机不联网，按规则化路径走人工兜底）"
    if strategy != "rule":
        return f"未知作答策略 {strategy!r}（只支持 rule / ai / None），转人工"
    if not quiz.options:
        return "弹题里解析不到任何可点选项（DOM 结构未知），已转人工"
    if not quiz.has_submit and quiz.kind is QuizKind.UNKNOWN:
        return "识别到疑似弹题弹层，但没有提交按钮、题型也判不出来；为避免误点，转人工"
    return None


async def _answer_with_rule(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    strategy: str | None,
    dismiss_timeout_s: float,
    poll_s: float,
    click_timeout_ms: int,
    clock: ClockFn,
    sleep: SleepFn,
) -> QuizResult:
    """规则作答主流程：点选（每步校验）→ 提交 → 确认弹层消失。"""
    rejection = _strategy_rejection(strategy, quiz)
    if rejection is not None:
        return QuizResult(status=QuizStatus.NEED_HUMAN, reason=rejection, quiz=quiz)
    targets = select_rule_targets(quiz)
    if not targets:
        return QuizResult(
            status=QuizStatus.NEED_HUMAN,
            reason="弹题选项全部不可点（disabled），转人工",
            quiz=quiz,
        )
    selected: list[int] = []
    for index in targets:
        option = _option_at(quiz, index)
        text = option.text if option is not None else ""
        for attempt in range(1, QUIZ_CLICK_ATTEMPTS + 1):
            failure = await _click_marked(
                page, option_selector(index), timeout_ms=click_timeout_ms, label=f"选项 {index}"
            )
            if failure is not None:
                return QuizResult(
                    status=QuizStatus.CLICK_FAILED,
                    reason=f"点选选项 {index}（{text}）失败：{failure}",
                    quiz=quiz,
                    selected=tuple(selected),
                )
            await sleep(poll_s)
            refreshed = await detect_quiz(page)
            if refreshed is None:
                if await _quiz_container_gone(page):
                    return QuizResult(
                        status=QuizStatus.ANSWERED,
                        reason=f"点选选项 {index}（{text}）后弹层自己消失，平台已收题",
                        quiz=quiz,
                        selected=(*selected, index),
                    )
                # 探针暂时读不到但容器还在：不臆造「已选中」，继续走提交 + 消失确认
                break
            if _option_checked(refreshed, index, text):
                break
            if attempt == QUIZ_CLICK_ATTEMPTS:
                return QuizResult(
                    status=QuizStatus.CLICK_FAILED,
                    reason=(
                        f"点选选项 {index}（{text}）{QUIZ_CLICK_ATTEMPTS} 次后仍然是未选中状态"
                        "（平台没接收这次点击，可能是 DOM 合成事件被拦）"
                    ),
                    quiz=refreshed,
                    selected=tuple(selected),
                )
        selected.append(index)
    # 提交：只认「提交/确定/交卷」文案（探针已按文案找到并打了标记）
    if quiz.has_submit:
        failure = await _click_marked(
            page, QUIZ_SUBMIT_SELECTOR, timeout_ms=click_timeout_ms, label="提交按钮"
        )
        if failure is not None:
            return QuizResult(
                status=QuizStatus.SUBMIT_FAILED,
                reason=f"提交按钮（{quiz.submit_text or '提交'}）点不动：{failure}",
                quiz=quiz,
                selected=tuple(selected),
            )
        if await _wait_quiz_gone(
            page, timeout_s=dismiss_timeout_s, poll_s=poll_s, clock=clock, sleep=sleep
        ):
            return QuizResult(
                status=QuizStatus.ANSWERED,
                reason=f"规则作答 + 提交成功，弹层在 {dismiss_timeout_s:g}s 内消失",
                quiz=quiz,
                selected=tuple(selected),
            )
        return QuizResult(
            status=QuizStatus.NOT_DISMISSED,
            reason=(
                f"已作答并点击「{quiz.submit_text or '提交'}」，但 {dismiss_timeout_s:g}s 内"
                "弹层没有消失（提交可能被校验拦下）"
            ),
            quiz=quiz,
            selected=tuple(selected),
        )
    autosubmit_s = min(dismiss_timeout_s, QUIZ_AUTOSUBMIT_WAIT_S)
    if await _wait_quiz_gone(
        page, timeout_s=autosubmit_s, poll_s=poll_s, clock=clock, sleep=sleep
    ):
        return QuizResult(
            status=QuizStatus.ANSWERED,
            reason="点完选项后弹层自己消失（没有提交按钮，平台自动收题）",
            quiz=quiz,
            selected=tuple(selected),
        )
    return QuizResult(
        status=QuizStatus.SUBMIT_FAILED,
        reason=(
            "弹层里找不到「提交/确定/交卷」按钮，已选项没有提交入口"
            f"（等了 {autosubmit_s:g}s 弹层也没自己消失），转人工"
        ),
        quiz=quiz,
        selected=tuple(selected),
    )


async def answer_quiz(
    page: QuizPage,
    quiz: QuizInfo,
    *,
    strategy: str | None = "rule",
    dump_dir: str | Path | None = None,
    dismiss_timeout_s: float | None = None,
    poll_s: float | None = None,
    click_timeout_ms: int | None = None,
    clock: ClockFn | None = None,
    sleep: SleepFn | None = None,
) -> QuizResult:
    """按策略作答一道弹题，返回带人话原因的结论（不抛异常）。

    规则策略（默认）：

    * 单选 / 未知题型：点第一个可见选项；
    * 多选：全选（真机题型拿不到时，全选比「点前两个」更容易命中平台口径）；
    * 判断：选文案为「正确/对/√/true」的那个；
    * 每次点选后都重新探测一次，确认该选项真的变成 selected（平台没接收就重试一次）；
    * 提交按钮按「提交/确定/交卷」文案匹配，点完在 dismiss_timeout_s（默认 10s）内
      确认弹层消失；不消失就是失败，不是成功。

    任何失败（解析不到选项 / 点不中 / 没提交按钮 / 提交后弹层不消失 / 异常）都返回
    非 ok 的 QuizResult，并带明确 reason；给了 dump_dir 时还会顺手落一份 DOM 采集
    （下次真机据此定选择器）。

    Args:
        page: 播放页（Playwright Page 或同构假对象）。
        quiz: detect_quiz 得到的弹题快照。
        strategy: "rule"（默认）/ "ai"（未接入，转人工）/ None（不自动作答，转人工）。
        dump_dir: 失败时落 DOM 的目录（None = 不落）。
        dismiss_timeout_s: 等弹层消失的上限（秒，默认 QUIZ_DISMISS_TIMEOUT_S）。
        poll_s: 轮询间隔（秒，默认 QUIZ_POLL_S）。
        click_timeout_ms: 单次点击上限（毫秒，默认 QUIZ_CLICK_TIMEOUT_MS）。
        clock / sleep: 时钟与等待（测试注入虚拟时钟；生产默认单调时钟 + asyncio.sleep）。
    """
    timer = clock or _default_clock
    waiter = sleep or _default_sleep
    started = timer()
    timeout_s = (
        QUIZ_DISMISS_TIMEOUT_S if dismiss_timeout_s is None else max(0.0, float(dismiss_timeout_s))
    )
    interval = QUIZ_POLL_S if poll_s is None else max(0.0, float(poll_s))
    click_ms = (
        QUIZ_CLICK_TIMEOUT_MS if click_timeout_ms is None else max(1, int(click_timeout_ms))
    )
    try:
        result = await _answer_with_rule(
            page,
            quiz,
            strategy=strategy,
            dismiss_timeout_s=timeout_s,
            poll_s=interval,
            click_timeout_ms=click_ms,
            clock=timer,
            sleep=waiter,
        )
    except Exception as err:  # noqa: BLE001 - 作答异常必须变成结论，不能炸掉播放循环
        LOGGER.warning("弹题自动作答出现未分类异常（转人工）：%s", err)
        result = QuizResult(
            status=QuizStatus.ERROR,
            reason=f"弹题自动作答异常：{type(err).__name__}: {err}",
            quiz=quiz,
        )
    dump_path: Path | None = None
    if not result.ok and dump_dir is not None:
        try:
            dump = await capture_quiz(page, dump_dir)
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


async def capture_quiz(
    page: QuizPage,
    out_dir: str | Path | None = None,
    *,
    note: str = "",
) -> QuizDump:
    """把当前弹题落成 quiz.html + quiz.png + meta.json + visible-text.txt（脱敏）。

    真机第一次遇到弹题时调用：拿到真实 DOM 片段之后才能定选择器（spec 的 .topic-title
    在真机 0 命中，就是没先采 DOM 的代价）。产物不含 cookie / 账号，可以安全外发。

    Args:
        page: 播放页（Playwright Page 或同构假对象）。
        out_dir: 输出目录（默认 _诊断/quiz-<时间戳>；不存在会创建）。
        note: 备注（写进 meta；调用方保证不含凭证）。
    """
    target = Path(out_dir) if out_dir is not None else new_quiz_dump_dir()
    target.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    quiz = await detect_quiz(page)
    html = quiz.container_html if quiz is not None else ""
    if not html:
        raw_html = await _call_optional(page, "content")
        if isinstance(raw_html, str):
            html = raw_html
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
    meta: dict[str, Any] = {
        "schema": QUIZ_SCHEMA,
        "captured_at": datetime.now(UTC).isoformat(),
        "note": note,
        "url": redact_url(_read_url(page)),
        "kind": quiz.kind.value if quiz is not None else None,
        "question": quiz.question if quiz is not None else None,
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
        "container_class": quiz.container_class if quiz is not None else None,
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

