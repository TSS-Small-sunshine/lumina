"""wisdom —— 智慧共享课 · 新版目录（child-info 系）· M1 目录采集。

真机事实（2026-12-15 实测，fixture 可离线回放，**不要凭上游 spec 猜**）:

* 课程页 `studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=...`；
* fixture `_诊断/probe-20261215-220657/course.html`（5.7 MB / 1534 行，目录区全部落在第 1389 行）：
  14 章 / 8 节 / **52 个 `div.child-info.hasvideo` 课时** / 2 个 `img.finish-icon` /
  1 个 `current` / 1 个 `aria-valuenow=68` 进度环。

对上游 spec（`_方案/spec/selectors.yaml` → `catalogs.wisdom`）的实测更正：

1. `complete`：上游写 `.child-check`，**本页 0 命中**；真机是 `img.finish-icon`（2 个）。
2. `current`：任务口径里的 `cur` **在 52 个课时上全都有**，不能当激活标记；
   只有 `current` token 是唯一的（1 个）。所以激活判定只取 `current`（见 `known_issue`）。
3. `progress`：`aria-valuenow` 的进度环**不是只挂在当前课时上**，本页挂在 1.2「从数据到知识」
   （`part1002167790`，68%），当前课时 1.1.1 反而没有环。解析规则因此按「有 aria 用它，
   否则有 finish-icon 视为 100，否则 None（**不用 0 冒充**）」执行。
4. 层级：章 `div.item > .item-main > .item-name`；节 `div.child > .child-info`（无 hasvideo）；
   课时 `div.child-info.hasvideo`（可能是节的子节点 `div.child.son`，也可能直接挂在章下，
   如 `1.2`）。`sort_no` 的段数就是层级：`1.2` = 章下直挂课时，`1.1.1` = 节下课时。

2026-12-15 第二轮真机更正（激活链路，务必按这个来）：

5. **不能用 `element.click()`**：DOM 合成点击（`isTrusted=false`）在本页会触发平台的反爬/校验路径——
   `current` 不会移动，约 3~5s 后主框架被跳到 `https://www.zhihuishu.com/`（目录消失）。
   这正是 `learn_one --lesson 1.2` 报 5s 激活超时的根因（见 `_诊断/recon-activate*`）。
6. **必须用真实鼠标事件**：`page.mouse.click(节点中心)`（Playwright 走 CDP Input，`isTrusted=true`）
   点击后 `current` 在 **0.3s 内**移到目标课时，播放器同时切到该课时视频。
7. **页面上会有整屏遮罩弹窗**（`学前必读` / `课程提醒`，`.el-overlay.ss2077-custom-modal`，
   关闭按钮是 `.ss2077-custom-title .icon`）：遮罩会挡住真实鼠标点击，点课时前要先关掉。
   这些弹窗的关闭状态会被平台记住，用户自己的浏览器里不一定还出现。

M1 范围：只做目录采集 + 定位/激活 + 进度读取；不做播放控制与弹题作答（那是后续里程碑）。
所有等待都有上限（需求 D3），超时/被阻断都抛异常不静默吞掉（base.CourseAdapter 约定）。

选择器来源：每条常量后面的注释写明 fixture 行号与字符偏移（行内片段可 grep 校验）。

T18 补充（课中弹题 / AI 随堂练习，2026-12-16 真机 quiz-20261216-090147）：

8. spec 里唯一的弹题选择器 QUIZ_TOPIC_TITLE_SELECTOR（overlays.yaml QUESTION_STUDYWISDOM 的
   ``.topic-title``）真机 **0 命中**；实际弹的是「AI 随堂练习」，容器是
   ``.ai-test-question-wrapper``（标题 ``.tit``、关闭 ``.close-box svg.icon-close``，选项没有
   input[type=radio]，见 quiz 模块 docstring）。本适配器因此把 ``_OVERLAY_RULES`` 里的 QUIZ
   配方换成实测容器 :data:`core.playback.quiz.QUIZ_MEASURED_CONTAINER_SELECTOR`（旧 ``.topic-title``
   仍保留为老结构快路径），两者都没命中时再用 :func:`core.playback.quiz.detect_quiz`
   的候选快照兜底（未知弹层）。
   真正是「关闭还是作答」由 core.playback.quiz.answer_quiz 决定（AI 练习优先关闭）；
   本适配器只负责「看见它、报出来、阻塞播放」。
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Final, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlparse, urlsplit

from core.events import OverlayKind
from core.platform.base import (
    BaseCourseAdapter,
    Catalog,
    Lesson,
    Overlay,
    PageLike,
    PlatformProgress,
    ProgressSource,
)
from core.playback.quiz import (
    QUIZ_MEASURED_CONTAINER_SELECTOR,
    QUIZ_TOPIC_TITLE_SELECTOR,
    QuizInfo,
    detect_quiz,
)

__all__ = [
    "ACTIVATE_POLL_MS",
    "ACTIVATE_STRATEGIES",
    "ACTIVATE_TIMEOUT_MS",
    "ActivateOutcome",
    "CATALOG_JS",
    "CLICK_TIMEOUT_MS",
    "CURRENT_IDS_JS",
    "HIT_TEST_JS",
    "POPUP_CLOSE_ATTEMPTS",
    "POPUP_CLOSE_SELECTOR",
    "POPUP_CLOSE_SETTLE_S",
    "STRATEGY_CLICK_NODE",
    "STRATEGY_CLICK_SORT",
    "STRATEGY_CLICK_TITLE",
    "STRATEGY_DBLCLICK_NODE",
    "STRATEGY_DOM_CLICK",
    "STRATEGY_OBSERVE_MS",
    "WISDOM_COURSE_HOSTS",
    "CATALOG_ROOT",
    "CHAPTER_SELECTOR",
    "CHAPTER_TITLE_SELECTOR",
    "CHILD_INFO_SELECTOR",
    "CHILD_SELECTOR",
    "COMPLETE_SELECTOR",
    "COURSE_TITLE_SELECTOR",
    "CURRENT_CLASS_TOKEN",
    "CatalogPage",
    "DURATION_SELECTOR",
    "LESSON_ID_ATTRIBUTE",
    "LESSON_SELECTOR",
    "LEVEL_CHAPTER",
    "LEVEL_LESSON",
    "LEVEL_SECTION",
    "PROGRESS_ATTRIBUTE",
    "PROGRESS_SELECTOR",
    "SORT_SELECTOR",
    "TITLE_SELECTOR",
    "WisdomActivateBlockedError",
    "WisdomActivateTimeoutError",
    "WisdomAdapter",
    "WisdomCatalog",
    "WisdomCatalogError",
    "WisdomLessonNotFoundError",
    "WisdomNode",
    "build_catalog",
    "course_title_from_text",
    "normalize_text",
    "parse_course_id",
    "parse_duration",
    "parse_percent",
    "parse_sort_no",
    "resolve_platform_progress",
    "split_class_tokens",
]

LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 选择器常量（wisdom 实测版）
#
# 来源标记格式：`第 <行> 行 @<字符偏移>`，指 `_诊断/probe-20261215-220657/course.html`。
# 该文件是课程页 `outerHTML` 原样快照，目录区整段都在第 1389 行，所以行号只用于定位区块，
# 精确位置靠字符偏移 + 行内片段（可用 `html[offset:offset+80]` 复核）。
# ---------------------------------------------------------------------------

#: 目录容器：`<div class="el-scrollbar catalogue">`（第 1389 行 @195375）。
#: 用它把 `.item` 限定在目录里——页面别处还有 7 个 `.item`（左侧 `wisdom-menu` 导航）。
CATALOG_ROOT: Final = ".catalogue"

#: 章节点：`<div class="item" id="part1001299058">`（第 1389 行 @195531）。
CHAPTER_SELECTOR: Final = ".item"

#: 章标题：`<div class="item-name">第一章：导论与基础</div>`（第 1389 行 @195630）。
CHAPTER_TITLE_SELECTOR: Final = ".item-name"

#: 节/课时的外层容器：`<div class="child">`（节）、`<div class="child son">`（节下课时），
#: 第 1389 行 @196183（第一个 `child son`）。
CHILD_SELECTOR: Final = ".child"

#: 单个节点信息块：`<div class="child-info ..." id="part...">`（第 1389 行 @195822 起）。
CHILD_INFO_SELECTOR: Final = ".child-info"

#: 课时：`<div class="child-info cur hasvideo">`，本页 52 个（`hasvideo` 计数 = 52）。
LESSON_SELECTOR: Final = ".child-info.hasvideo"

#: 编号：`<div class="child-sort"><span>1.1.1</span>`（第 1389 行 @195892）。
SORT_SELECTOR: Final = ".child-sort > span"

#: 时长：`<div class="child-time"><span>00:10:17</span>`（第 1389 行 @196573，挂在 1.1.1 内）。
#: 只有视频课时有这个节点（`child-time` 计数 = 52 = hasvideo 计数）。
DURATION_SELECTOR: Final = ".child-time > span"

#: 标题：`<span title="判别式/生成式AI" class="child-name">判别式/生成式AI</span>`；
#: `title` 属性与文本一致（第 1389 行 @196090），优先读 `title` 属性。
TITLE_SELECTOR: Final = ".child-name"

#: 完成标记：`<img class="finish-icon ...">`，**直接挂在 `child-info` 下**（第 1389 行 @196316、
#: @196995，本页只有 2 个）。上游 spec 的 `.child-check` 在本页 0 命中，已更正。
COMPLETE_SELECTOR: Final = "img.finish-icon"

#: 当前课时：class token 只有一个 `current`（第 1389 行 @196232：`child-info current cur hasvideo`）。
#: 注意 `cur` 在全部 52 个课时上都有，**不能**作为激活标记（见模块 docstring 更正 2）。
CURRENT_CLASS_TOKEN: Final = "current"

#: 进度环：`<div class="el-progress ..." role="progressbar" aria-valuenow="68">`
#: （第 1389 行 @197805，挂在 1.2 `part1002167790` 内）；只对「有进度的课时」渲染，不是每个课时都有。
PROGRESS_SELECTOR: Final = ".el-progress[role='progressbar'][aria-valuenow]"

#: 进度属性名：`aria-valuenow`（真机为真实百分比 0~100，可直接用）。
PROGRESS_ATTRIBUTE: Final = "aria-valuenow"

#: 课程名：`<div class="course-name"><span>课程名称:</span><span>人工智能通识基础（大模型篇）</span></div>`
#: （第 1375 行 @174790）。文本带「课程名称:」前缀，读取后要剥掉（见 `course_title_from_text`）。
COURSE_TITLE_SELECTOR: Final = ".course-name"

#: 课时 id 属性：`id="part1001764449"`，直接挂在 `child-info` 上（本页 52/52 都有），
#: 断点续刷（C10）与定位都靠它。
LESSON_ID_ATTRIBUTE: Final = "id"

#: 目录层级（语义层级，不是 DOM 深度）：章 1 / 节 2 / 课时 3。
#: 章下直挂的课时（`1.2`）DOM 深度只有 2，但语义仍是课时，所以 level 仍是 3。
LEVEL_CHAPTER: Final = 1
LEVEL_SECTION: Final = 2
LEVEL_LESSON: Final = 3

#: 交互等待上限（需求 D3：所有等待有上限）。
#: ACTIVATE_TIMEOUT_MS 是**整次激活**的总预算（多策略共享，不是每个策略各给一次）。
ACTIVATE_TIMEOUT_MS: Final = 6_000
ACTIVATE_POLL_MS: Final = 100
#: 单个策略点击后的观察上限（毫秒）：真机 current 迁移 <300ms，给 1.5s 足够，
#: 剩下的预算留给后面的策略（滚+点节点 → 点标题 → 双击 → 点编号退避）。
STRATEGY_OBSERVE_MS: Final = 1_500
#: 单次点击（滚动 + 定位 + 鼠标事件）的上限（毫秒）。
CLICK_TIMEOUT_MS: Final = 2_000

#: 激活点击策略 id（元组顺序即退避顺序：滚动+点节点 → 点标题 → 双击 → 点编号）。
#: 真机实测：策略 1 就成功（2026-12-15 第二轮，_诊断/recon-activate9）。
STRATEGY_CLICK_NODE: Final = "click-node"
STRATEGY_CLICK_TITLE: Final = "click-title"
STRATEGY_DBLCLICK_NODE: Final = "dblclick-node"
STRATEGY_CLICK_SORT: Final = "click-sort"
#: 旧实现（element.click()，DOM 合成点击）。**会触发平台反爬**：current 不动、约 3~5s 后
#: 主框架被跳到 www.zhihuishu.com。只留给诊断脚本复现问题，生产激活绝不使用。
STRATEGY_DOM_CLICK: Final = "dom-click"
ACTIVATE_STRATEGIES: Final = (
    STRATEGY_CLICK_NODE,
    STRATEGY_CLICK_TITLE,
    STRATEGY_DBLCLICK_NODE,
    STRATEGY_CLICK_SORT,
)

#: 整屏遮罩弹窗（学前必读 / 课程提醒）的关闭按钮：.el-overlay.ss2077-custom-modal 里
#: .ss2077-custom-title .icon（真机是右上角 × 图片）。遮罩会挡住真实鼠标点击，
#: 不关掉就点不到课时（2026-12-15 第二轮真机证据）。
POPUP_CLOSE_SELECTOR: Final = ".ss2077-custom-modal .ss2077-custom-title .icon"
#: 关弹窗的最多尝试轮数（每轮点掉一个可见弹窗）。
POPUP_CLOSE_ATTEMPTS: Final = 4
#: 点掉一个弹窗后的等待（秒）：等遮罩动画/状态落下去再点下一个。
POPUP_CLOSE_SETTLE_S: Final = 0.25

#: wisdom 课程页/播放页的域名（激活后用它判断「页面是不是被跳走了」）。
#: 注意 www.zhihuishu.com 是门户首页，**故意不算**课程域：点课时后跳到那里就是被踢了。
WISDOM_COURSE_HOSTS: Final = (
    "studywisdomh5.zhihuishu.com",
    "wisdom-mooc.zhihuishu.com",
    "studyvideoh5.zhihuishu.com",
)

_DURATION_RE: Final = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{1,2})$")
_SORT_NO_RE: Final = re.compile(r"^\d+(?:\.\d+)*$")
_PERCENT_RE: Final = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_ID_SAFE_RE: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_COURSE_TITLE_LABEL_RE: Final = re.compile(r"^\s*课程名称\s*[:：]\s*")

# ---------------------------------------------------------------------------
# 异常：目录/定位/激活失败都往上抛，由状态机分类成 FailureReason（base 约定）
# ---------------------------------------------------------------------------


class WisdomCatalogError(RuntimeError):
    """目录结构不认识，或一个课时都没采到（不静默返回空目录）。"""


class WisdomLessonNotFoundError(LookupError):
    """按 lesson_id / sort_no / 序号都定位不到目标课时。"""


class WisdomActivateTimeoutError(TimeoutError):
    """点击课时后限时内没等到目标课时变成 current（多策略退避，预算共享）。"""


class WisdomActivateBlockedError(RuntimeError):
    """激活被挡住：验证码/弹题等需人工处理的干扰层，或点击后页面被跳走。

    与 :class:`WisdomActivateTimeoutError` 的区别：这类失败**再等也不会好**，
    所以要立刻带明确原因上抛，而不是干等满 5s（需求 D3）。
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"课时激活被阻断：{reason}")


# ---------------------------------------------------------------------------
# 激活结果（CourseAdapter.activate 协议返回 None；wisdom 额外返回这个枚举，
# 让 learn_one 能区分「本来就是当前课时」和「点击真的把 current 移过去了」）
# ---------------------------------------------------------------------------


class ActivateOutcome(StrEnum):
    """一次激活的三种结果（需求：不许把 already-active 冒充成 activated）。"""

    ALREADY_ACTIVE = "already-active"
    ACTIVATED = "activated"
    NOT_ACTIVATED = "not-activated"


# ---------------------------------------------------------------------------
# 纯函数解析层（不碰页面，单测直接喂字符串/行数据）
# ---------------------------------------------------------------------------


def normalize_text(raw: object) -> str | None:
    """压空白去首尾；空串按「读不到」处理（返回 ``None``，不返回空串）。"""
    if raw is None:
        return None
    text = " ".join(str(raw).split())
    return text or None


def parse_duration(raw: object) -> float | None:
    """``00:10:17`` / ``10:17`` → 秒；格式不认识返回 ``None``（不归 0）。"""
    text = normalize_text(raw)
    if text is None:
        return None
    matched = _DURATION_RE.match(text)
    if matched is None:
        return None
    hours = int(matched.group(1)) if matched.group(1) else None
    minutes, seconds = int(matched.group(2)), int(matched.group(3))
    if seconds > 59 or (hours is not None and minutes > 59):
        return None
    return float((hours or 0) * 3600 + minutes * 60 + seconds)


def parse_sort_no(raw: object) -> str | None:
    """目录编号只接受 ``1`` / ``1.1`` / ``1.1.1`` 这类点分数字。"""
    text = normalize_text(raw)
    if text is None or _SORT_NO_RE.match(text) is None:
        return None
    return text


def parse_percent(raw: object) -> float | None:
    """平台百分比：去 ``%`` → float → 夹到 [0, 100]；读不到返回 ``None``。

    与上游相反：上游把格式错误静默归 0（65% 误判根因），这里一律返回 ``None``，
    让上层知道「没读到」，**不要拿 0 当真实进度**（base.PlatformProgress 约定）。
    """
    text = normalize_text(raw)
    if text is None:
        return None
    if text.endswith("%"):
        text = text[:-1].strip()
    if _PERCENT_RE.match(text) is None:
        return None
    value = float(text)
    if not math.isfinite(value):
        return None
    return min(max(value, 0.0), 100.0)


def split_class_tokens(raw: object) -> frozenset[str]:
    """class 属性按空格切 token（``current-next`` 不会被误判成 ``current``）。"""
    text = normalize_text(raw)
    return frozenset(text.split()) if text else frozenset()


def resolve_platform_progress(progress_raw: object, *, is_complete: bool) -> float | None:
    """wisdom 平台进度规则（真机实测）：

    1. 有 ``aria-valuenow`` → 用它（本页 68 的真实百分比）；
    2. 否则有 ``img.finish-icon`` → 视为 100；
    3. 两者都没有 → ``None``（**不要用 0 冒充**）。
    """
    percent = parse_percent(progress_raw)
    if percent is not None:
        return percent
    return 100.0 if is_complete else None


def course_title_from_text(raw: object) -> str | None:
    """``课程名称:人工智能通识基础（大模型篇）`` → ``人工智能通识基础（大模型篇）``。"""
    text = normalize_text(raw)
    if text is None:
        return None
    return normalize_text(_COURSE_TITLE_LABEL_RE.sub("", text))


def parse_course_id(url: str) -> str | None:
    """课程 id：wisdom 链接在 ``recruitAndCourseId``，兜底 ``courseId``。"""
    query = parse_qs(urlparse(url or "").query)
    for key in ("recruitAndCourseId", "courseId"):
        values = query.get(key)
        if values and values[0]:
            return values[0]
    return None

# ---------------------------------------------------------------------------
# DOM 采集脚本：一次 evaluate 采完整棵目录（74 个节点），避免 52 次 round-trip
# ---------------------------------------------------------------------------

#: 返回 ``{"course_title": str | None, "rows": [ {...}, ... ]}``。
#: 行内只放原始字符串（title/sort/duration/aria 原值），格式解析全部交给上面的纯函数。
#: 注意：JS 里的选择器与上面模块常量一一对应（内联是为了单次 evaluate 拿到整棵目录），
#: 改常量时必须同步改这里；单测 tests/test_wisdom_adapter.py 会拿真机 fixture 校验两者一致。
#: 章节点用「有 `.item-main > .item-name`」过滤：页面别处还有 7 个 `.item`（左侧导航）。
CATALOG_JS: Final = r"""
() => {
  const root = document.querySelector('.catalogue') || document.body;
  const text = (node) => (node && node.textContent ? node.textContent.trim() : null);
  const rows = [];
  const chapters = Array.from(root.querySelectorAll(".item")).filter(
    (item) => item.querySelector(":scope > .item-main > .item-name") !== null
  );
  for (const item of chapters) {
    rows.push({
      level: 1,
      title: text(item.querySelector(":scope > .item-main > .item-name")),
      sort_no: null,
      duration_raw: null,
      progress_raw: null,
      complete: false,
      current: item.classList.contains("current"),
      lesson_id: item.getAttribute("id"),
      has_video: false,
    });
    // 用后代选择器按文档顺序取：节（div.child）与节下课时（div.child.son）都要，
    // 只取 `:scope > .child` 会漏掉 29 个嵌套课时（本页 31 顶层 + 29 嵌套 = 60 个 child-info）。
    for (const child of Array.from(item.querySelectorAll(".child"))) {
      const info = child.querySelector(":scope > .child-info");
      if (info === null) continue;
      const hasVideo = info.classList.contains("hasvideo");
      const titleNode = info.querySelector(".child-name");
      const progressNode = info.querySelector(`.el-progress[role='progressbar'][aria-valuenow]`);
      rows.push({
        level: hasVideo ? 3 : 2,
        nested: child.classList.contains("son"),
        title: titleNode ? (titleNode.getAttribute("title") || text(titleNode)) : null,
        sort_no: text(info.querySelector(".child-sort > span")),
        duration_raw: text(info.querySelector(".child-time > span")),
        progress_raw: progressNode ? progressNode.getAttribute("aria-valuenow") : null,
        complete: info.querySelector("img.finish-icon") !== null,
        current: info.classList.contains("current"),
        lesson_id: info.getAttribute("id"),
        has_video: hasVideo,
      });
    }
  }
  return {course_title: text(document.querySelector(".course-name")), rows: rows};
}
"""

#: 当前课时标记快照：只读 ``.child-info.current`` 的 id + 编号。
#: 激活判定按**目标身份**（id / sort_no）比对，而不是「页面上某处有 current」。
CURRENT_IDS_JS: Final = r"""
() => Array.from(document.querySelectorAll(".child-info.current")).map((el) => {
  const sortNode = el.querySelector(":scope > .child-sort > span");
  return {
    id: el.getAttribute("id"),
    sort_no: sortNode ? (sortNode.textContent || "").trim() : null,
  };
})
"""

#: 点击点命中测试：返回该点最上层元素是否落在目标课时节点里。
#: ``self === false`` 说明有遮罩/弹窗盖住了点击点（真机「学前必读」遮罩就靠它发现）。
HIT_TEST_JS: Final = r"""
([x, y, lessonId]) => {
  const el = document.elementFromPoint(x, y);
  if (el === null) return {self: false, tag: null, cls: null, node_id: null};
  const node = el.closest(".child-info");
  const sameNode = node !== null && (lessonId === null || node.getAttribute("id") === lessonId);
  return {
    self: sameNode,
    tag: el.tagName,
    cls: String(el.className || "").slice(0, 120),
    node_id: node === null ? null : node.getAttribute("id"),
  };
}
"""

# ---------------------------------------------------------------------------
# 目录数据模型与组装（纯函数）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WisdomNode:
    """目录树的一个节点：章（level 1）/ 节（level 2）/ 课时（level 3）。"""

    index: int
    level: int
    title: str
    sort_no: str | None = None
    duration_s: float | None = None
    platform_progress: float | None = None
    is_complete: bool = False
    is_current: bool = False
    lesson_id: str | None = None
    has_video: bool = False
    parent_index: int | None = None


@dataclass(frozen=True, slots=True)
class WisdomCatalog:
    """wisdom 目录的完整解析结果：树节点 + 扁平课时 + 课程元信息。"""

    nodes: tuple[WisdomNode, ...] = ()
    lessons: tuple[Lesson, ...] = ()
    course_title: str | None = None
    course_id: str | None = None

    @property
    def chapters(self) -> tuple[WisdomNode, ...]:
        """章节点（level 1），本页 14 个。"""
        return tuple(node for node in self.nodes if node.level == LEVEL_CHAPTER)

    @property
    def sections(self) -> tuple[WisdomNode, ...]:
        """节节点（level 2，无 hasvideo），本页 8 个。"""
        return tuple(node for node in self.nodes if node.level == LEVEL_SECTION)

    @property
    def completed_lessons(self) -> tuple[Lesson, ...]:
        """平台标完成的课时（本页 2 条）。"""
        return tuple(lesson for lesson in self.lessons if lesson.is_complete)

    @property
    def current_node(self) -> WisdomNode | None:
        """带 ``current`` token 的节点（本页恰好 1 个）。"""
        return next((node for node in self.nodes if node.is_current), None)

    @property
    def current_lesson(self) -> Lesson | None:
        """当前课时（按节点顺序折算成扁平课时序号）。"""
        node = self.current_node
        if node is None or node.level != LEVEL_LESSON:
            return None
        position = sum(
            1 for other in self.nodes if other.level == LEVEL_LESSON and other.index < node.index
        )
        return self.lessons[position] if position < len(self.lessons) else None


def _rows_from_raw(raw: object) -> list[Mapping[str, object]]:
    """从 evaluate 结果取出 rows（也接受直接传 list，方便纯函数单测）。"""
    payload: object = raw.get("rows") if isinstance(raw, Mapping) else raw
    if not isinstance(payload, Sequence) or isinstance(payload, (str, bytes)):
        return []
    return [row for row in payload if isinstance(row, Mapping)]


def _coerce_level(raw: object) -> int | None:
    """只接受 1/2/3；bool 与乱值一律丢掉（不臆造层级）。"""
    if isinstance(raw, bool):
        return None
    try:
        level = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return level if level in (LEVEL_CHAPTER, LEVEL_SECTION, LEVEL_LESSON) else None


def _normalize_lesson_id(raw: object) -> str | None:
    """课时 id 只留可安全放进 ``#id`` 选择器的形态（如 ``part1001764449``）。"""
    text = normalize_text(raw)
    if text is None or _ID_SAFE_RE.match(text) is None:
        return None
    return text


def build_catalog(
    raw: object,
    *,
    course_title: str | None = None,
    course_id: str | None = None,
) -> WisdomCatalog:
    """把 evaluate 出来的行数据组装成目录（纯函数：单测喂假行即可，不碰浏览器）。"""
    if course_title is None and isinstance(raw, Mapping):
        course_title = course_title_from_text(raw.get("course_title"))
    nodes: list[WisdomNode] = []
    lessons: list[Lesson] = []
    current_chapter: int | None = None
    current_section: int | None = None
    for row in _rows_from_raw(raw):
        level = _coerce_level(row.get("level"))
        if level is None:
            continue
        node_index = len(nodes)
        if level == LEVEL_CHAPTER:
            parent_index = None
            current_chapter, current_section = node_index, None
            fallback_title = f"未命名章 {node_index + 1}"
        elif level == LEVEL_SECTION:
            parent_index = current_chapter
            current_section = node_index
            fallback_title = f"未命名节 {node_index + 1}"
        else:
            # 只有嵌套在节里的课时（div.child.son）才归到节；章下直挂的课时（如 1.2）归章。
            # 这里必须看 DOM 的 son 标记，不能只看「前面出现过节」，否则 1.2 会被错挂到 1.1 节下。
            nested = bool(row.get("nested"))
            parent_index = (
                current_section if nested and current_section is not None else current_chapter
            )
            fallback_title = f"课时 {len(lessons) + 1}"
        complete_icon = bool(row.get("complete"))
        progress = resolve_platform_progress(row.get("progress_raw"), is_complete=complete_icon)
        node = WisdomNode(
            index=node_index,
            level=level,
            title=normalize_text(row.get("title")) or fallback_title,
            sort_no=parse_sort_no(row.get("sort_no")),
            duration_s=parse_duration(row.get("duration_raw")),
            platform_progress=progress,
            is_complete=complete_icon or (progress is not None and progress >= 100.0),
            is_current=bool(row.get("current")),
            lesson_id=_normalize_lesson_id(row.get("lesson_id")),
            has_video=bool(row.get("has_video")) or level == LEVEL_LESSON,
            parent_index=parent_index,
        )
        nodes.append(node)
        if level == LEVEL_LESSON:
            lessons.append(
                Lesson(
                    index=len(lessons),
                    title=node.title,
                    level=LEVEL_LESSON,
                    platform_progress=node.platform_progress,
                    is_complete=node.is_complete,
                    lesson_id=node.lesson_id,
                    page_index=node_index,
                    sort_no=node.sort_no,
                    duration_s=node.duration_s,
                )
            )
    return WisdomCatalog(
        nodes=tuple(nodes),
        lessons=tuple(lessons),
        course_title=course_title,
        course_id=course_id,
    )


# ---------------------------------------------------------------------------
# 页面能力投影 + 干扰层配方
# ---------------------------------------------------------------------------


@runtime_checkable
class CatalogPage(PageLike, Protocol):
    """wisdom 真正需要的页面能力（Playwright ``Page`` 的子集；单测可传假对象）。"""

    def locator(self, selector: str) -> Any: ...

    async def evaluate(self, expression: str, arg: Any = None) -> Any: ...


#: 已知干扰层配方：(选择器, 类型, 说明, 是否阻塞)。
#: 选择器来源 ``_方案/spec/overlays.yaml`` 的 ``detect.selectors``。
#: 必须按可见性判定：本页 12 个 ``.ss2077-custom-modal`` 常驻 DOM 但全部不可见，
#: 用 ``count>0`` 会每门课都误报「有弹窗」（spec 里 LEGACY_STUDYTIME_POPUP 的同类坑）。
_OVERLAY_RULES: Final = (
    (
        # 实测容器（2026-12-16 真机 quiz-20261216-090147）：AI 随堂练习的 .ai-test-question-wrapper。
        # 命中不了时由 overlays() 里的 detect_quiz 候选快照兜底（老结构 / 未知弹层）。
        QUIZ_MEASURED_CONTAINER_SELECTOR,
        OverlayKind.QUIZ,
        "课中弹题 / AI 随堂练习（实测 .ai-test-question-wrapper，2026-12-16）",
        True,
    ),
    (
        # spec 的旧弹题选择器（overlays.yaml QUESTION_STUDYWISDOM，真机 0 命中）：
        # 只当「平台回滚到老结构」的快路径；实测容器不命中时它才可能出现在页面上。
        QUIZ_TOPIC_TITLE_SELECTOR,
        OverlayKind.QUIZ,
        "旧版课中弹题（overlays.yaml QUESTION_STUDYWISDOM；真机 0 命中，仅老结构兜底）",
        True,
    ),
    (
        ".ss2077-custom-modal .ss2077-custom-dialog",
        OverlayKind.POPUP,
        "ss2077 自定义弹窗（overlays.yaml PREREAD_POPUP）",
        False,
    ),
    (
        ".yidun_popup .yidun_modal",
        OverlayKind.CAPTCHA,
        "易盾安全验证（overlays.yaml VERIFY_YIDUN）",
        True,
    ),
    (
        "[id^='tcaptcha_transform']",
        OverlayKind.CAPTCHA,
        "易盾验证容器（overlays.yaml VERIFY_YIDUN）",
        True,
    ),
)


async def _read_progress_markers(node: Any) -> tuple[str | None, bool]:
    """从一个课时节点读 ``(aria-valuenow 原值, 是否有 finish-icon)``。"""
    bar = node.locator(PROGRESS_SELECTOR)
    progress_raw: str | None = None
    if await bar.count() > 0:
        progress_raw = await bar.first.get_attribute(PROGRESS_ATTRIBUTE)
    finish = node.locator(COMPLETE_SELECTOR)
    return progress_raw, await finish.count() > 0


#: 干扰层扫描上限：本页 12 个常驻隐藏 modal，逐个 is_visible/bounding_box 太贵。
_OVERLAY_SCAN_LIMIT: Final = 3


def _page_url(page: object) -> str:
    """读页面 URL（异常时返回空串，不打断激活流程）。"""
    try:
        return str(getattr(page, "url", "") or "").strip()
    except Exception:
        return ""


def _viewport_size(page: object) -> tuple[int, int] | None:
    """读页面视口尺寸；读不到返回 ``None``（假页可以没有）。"""
    try:
        size = getattr(page, "viewport_size", None)
    except Exception:
        return None
    if not isinstance(size, Mapping):
        return None
    width, height = size.get("width"), size.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return width, height
    return None


def _box_in_viewport(
    box: Mapping[str, object] | None, viewport: tuple[int, int] | None
) -> bool:
    """矩形是否与视口相交。

    真机坑：``#tcaptcha_transform_dy`` 是离屏预加载的易盾容器（y=-1000000，300x153），
    Playwright 的 ``is_visible()`` 对它返回 True；只按可见性判会误报「有验证码」。
    """
    if not isinstance(box, Mapping):
        return False
    try:
        x = float(box["x"])  # type: ignore[arg-type]
        y = float(box["y"])  # type: ignore[arg-type]
        width = float(box["width"])  # type: ignore[arg-type]
        height = float(box["height"])  # type: ignore[arg-type]
    except (KeyError, TypeError, ValueError):
        return False
    if width <= 1.0 or height <= 1.0:
        return False
    if viewport is None:
        return True
    vw, vh = viewport
    return x < vw and x + width > 0 and y < vh and y + height > 0


def _box_center(box: Mapping[str, object]) -> tuple[float, float]:
    """矩形中心点（Playwright ``mouse`` 用视口坐标）。"""
    x = float(box["x"])  # type: ignore[arg-type]
    y = float(box["y"])  # type: ignore[arg-type]
    width = float(box["width"])  # type: ignore[arg-type]
    height = float(box["height"])  # type: ignore[arg-type]
    return x + width / 2.0, y + height / 2.0


def _is_course_url(url: str) -> bool:
    """URL 是否还在 wisdom 课程域（激活后用来发现「点击被平台踢到门户首页」）。"""
    lowered = (url or "").lower()
    return any(host in lowered for host in WISDOM_COURSE_HOSTS)


def _describe_overlay(overlay: Overlay) -> str:
    """阻塞干扰层 → 人话原因（直接进 blocked 异常文案）。"""
    detail = overlay.detail or overlay.handle
    return f"页面有需要人工处理的干扰层（{overlay.kind.value}：{detail}）"
# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------


class WisdomAdapter(BaseCourseAdapter):
    """智慧共享课（新版目录）：目录采集 + 课时定位/激活 + 进度读取（M1）。"""

    id: ClassVar[str] = "wisdom"
    display_name: ClassVar[str] = "智慧共享课（新版目录，child-info）"
    #: URL 弱特征：新版共享课主域 `studywisdomh5`（真机实测入口）；`wisdom-mooc` 是融合课/共享课
    #: 的另一入口（fusion 优先级更高，会先命中）。**`studyvideoh5` 故意不放进来**：那是旧版播放域，
    #: 放进来会让 legacy 页面被误判成 wisdom（wisdom 优先级 30 高于 legacy 40），
    #: 旧版页改由 probe_markers（`.clearfix.video`）在探测阶段确认。
    url_hints: ClassVar[tuple[str, ...]] = (
        "studywisdomh5.zhihuishu.com",
        "wisdom-mooc.zhihuishu.com",
    )
    probe_markers: ClassVar[tuple[str, ...]] = (LESSON_SELECTOR, CATALOG_ROOT)
    exclusive: ClassVar[bool] = False

    def __init__(self) -> None:
        self._last_catalog: WisdomCatalog | None = None

    @property
    def last_catalog(self) -> WisdomCatalog | None:
        """最近一次采集的完整目录树（含章/节，给 UI 与断点续刷用）。"""
        return self._last_catalog

    async def catalog_detail(self, page: CatalogPage) -> WisdomCatalog:
        """采整棵目录（章/节/课时）并返回带层级的解析结果。"""
        raw = await page.evaluate(CATALOG_JS)
        detail = build_catalog(raw, course_id=parse_course_id(getattr(page, "url", "") or ""))
        if not detail.lessons:
            raise WisdomCatalogError(
                "wisdom 目录里没有采到任何 .child-info.hasvideo 课时，目录结构可能已改版"
                f"（选择器见 {__name__} 模块常量，fixture 见 _诊断/probe-20261215-220657/course.html）"
            )
        self._last_catalog = detail
        return detail

    async def catalog(self, page: CatalogPage) -> Catalog:
        """CourseAdapter 协议方法：返回可播放课时的 ``Catalog``（本页 52 条，扁平 index 0 起）。"""
        detail = await self.catalog_detail(page)
        return Catalog(
            platform_id=self.id,
            lessons=detail.lessons,
            course_title=detail.course_title,
            course_id=detail.course_id,
        )

    async def _locate(self, page: CatalogPage, lesson: Lesson) -> Any | None:
        """定位课时节点：``#lesson_id`` → ``:has(sort_no)`` → 第 ``index`` 个课时。"""
        if lesson.lesson_id and _ID_SAFE_RE.match(lesson.lesson_id):
            locator = page.locator(f"#{lesson.lesson_id}")
            if await locator.count() > 0:
                return locator.first
        if lesson.sort_no and _SORT_NO_RE.match(lesson.sort_no):
            locator = page.locator(
                f"{LESSON_SELECTOR}:has(> {SORT_SELECTOR}:text-is('{lesson.sort_no}'))"
            )
            if await locator.count() > 0:
                return locator.first
        locator = page.locator(LESSON_SELECTOR)
        if lesson.index < await locator.count():
            return locator.nth(lesson.index)
        return None

    async def locate_lesson(self, page: CatalogPage, lesson: Lesson) -> Any | None:
        """公开的课时节点定位（诊断脚本复用，避免再抄一份选择器逻辑）。"""
        return await self._locate(page, lesson)

    async def activate(
        self,
        page: CatalogPage,
        lesson: Lesson,
        *,
        timeout_ms: int = ACTIVATE_TIMEOUT_MS,
    ) -> ActivateOutcome:
        """激活目标课时：真实鼠标点击 + 有上限的多策略退避，并回报三种结果。

        真机结论（2026-12-15 第二轮，见 ``_诊断/recon-activate9``）：

        * ``element.click()``（DOM 合成点击，``isTrusted=false``）**会触发平台反爬**：
          ``current`` 不动，约 3~5s 后主框架被跳到 ``https://www.zhihuishu.com/``（目录消失）。
          这正是旧实现报「5s 内没有出现 current」的根因；
        * 改成 ``page.mouse.click(节点中心)``（Playwright 走 CDP，``isTrusted=true``）后，
          ``current`` 在 **0.3s 内**移到目标课时，播放器同时切到该课时视频；
        * 页面可能有整屏提醒弹窗（学前必读 / 课程提醒）遮住目录，真实鼠标点会被遮罩吃掉，
          所以点击前先 :meth:`dismiss_known_popups`。

        策略顺序（总预算 ``timeout_ms`` 共享）：滚动+点节点中心 → 点标题 → 双击节点 → 点编号。

        Returns:
            :class:`ActivateOutcome`：``ALREADY_ACTIVE``（进函数时目标就是 current，**没有点击**）
            或 ``ACTIVATED``（点击后 current 移到目标）。

        Raises:
            WisdomLessonNotFoundError: 定位不到目标课时。
            WisdomActivateBlockedError: 有需人工处理的干扰层，或点击后页面被跳走（不等满预算）。
            WisdomActivateTimeoutError: 预算内所有策略都没把 current 移到目标。
        """
        if timeout_ms <= 0:
            raise ValueError(f"timeout_ms 必须为正数：{timeout_ms}")
        locator = await self._locate(page, lesson)
        if locator is None:
            raise WisdomLessonNotFoundError(
                f"wisdom 目录里找不到课时：{lesson.title!r}"
                f"（lesson_id={lesson.lesson_id} sort_no={lesson.sort_no} index={lesson.index}）"
            )
        if await self.is_active(page, lesson):
            return ActivateOutcome.ALREADY_ACTIVE
        await self.dismiss_known_popups(page, budget_ms=min(CLICK_TIMEOUT_MS, timeout_ms))
        blocking = await self.blocking_overlay(page)
        if blocking is not None:
            raise WisdomActivateBlockedError(_describe_overlay(blocking))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000.0
        start_url = _page_url(page)
        failures: list[str] = []
        for strategy in ACTIVATE_STRATEGIES:
            remaining = deadline - loop.time()
            if remaining <= 0.0:
                break
            target = await self._strategy_locator(locator, strategy)
            if target is None:
                failures.append(f"{strategy}: 找不到可点元素")
                continue
            click_budget_ms = int(min(CLICK_TIMEOUT_MS, max(remaining, 0.2) * 1000))
            try:
                await self._click_target(
                    page, target, strategy=strategy, lesson=lesson, timeout_ms=click_budget_ms
                )
            except WisdomActivateBlockedError:
                raise
            except Exception as err:  # noqa: BLE001 - 单策略失败不终止，继续退避
                failures.append(f"{strategy}: 点击失败 {type(err).__name__}: {err}")
                continue
            observe_ms = int(max(min(STRATEGY_OBSERVE_MS, (deadline - loop.time()) * 1000), 0))
            if await self._observe_activation(page, lesson, observe_ms, start_url):
                return ActivateOutcome.ACTIVATED
            failures.append(f"{strategy}: 点击后 {observe_ms}ms 内 current 没到目标")
        detail = "；".join(failures) if failures else "没有可执行的策略"
        raise WisdomActivateTimeoutError(
            f"点击课时后 {timeout_ms}ms 内没有把 {CURRENT_CLASS_TOKEN} 标记移到目标课时："
            f"{lesson.title!r}（已尝试：{detail}）"
        )

    async def is_active(self, page: CatalogPage, lesson: Lesson) -> bool:
        """目标课时是否是当前课时：按 **id / sort_no 身份**比对。

        ``cur`` 在 52 个课时上全都有，不能当激活标记；``current`` 也可能出现在章/节节点上。
        所以这里读「所有带 current 的 ``.child-info`` 的 id + 编号」，只认目标自己的身份；
        别的课时是 current 时返回 ``False``（防串课）。读不到标记列表时才退回节点 class 判定。
        """
        if lesson.lesson_id or lesson.sort_no:
            markers = await self._current_markers(page)
            if markers is not None:
                for marker_id, marker_sort in markers:
                    if lesson.lesson_id and marker_id == lesson.lesson_id:
                        return True
                    if lesson.sort_no and marker_sort == lesson.sort_no:
                        return True
                return False
        locator = await self._locate(page, lesson)
        if locator is None:
            return False
        return CURRENT_CLASS_TOKEN in split_class_tokens(await locator.get_attribute("class"))

    async def _current_markers(
        self, page: CatalogPage
    ) -> tuple[tuple[str | None, str | None], ...] | None:
        """读所有 ``.child-info.current`` 的 ``(id, sort_no)``；页面不支持 evaluate 时返回 None。"""
        try:
            raw = await page.evaluate(CURRENT_IDS_JS)
        except Exception:
            return None
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            return None
        markers: list[tuple[str | None, str | None]] = []
        for row in raw:
            if not isinstance(row, Mapping):
                continue
            markers.append((_normalize_lesson_id(row.get("id")), parse_sort_no(row.get("sort_no"))))
        return tuple(markers)

    async def dismiss_known_popups(
        self, page: CatalogPage, *, budget_ms: int = CLICK_TIMEOUT_MS
    ) -> int:
        """关掉挡在目录上的整屏提醒弹窗（学前必读 / 课程提醒），返回关掉的个数。

        这些弹窗用 ``.el-overlay.ss2077-custom-modal`` 铺满整屏，真实鼠标点课时会先点到遮罩上，
        所以激活前必须点掉右上角的 ×（``POPUP_CLOSE_SELECTOR``）。关不掉时返回已关数量，
        由后续点击点命中测试给出明确的 blocked 原因。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(budget_ms, 0) / 1000.0
        closed = 0
        for _ in range(POPUP_CLOSE_ATTEMPTS):
            if loop.time() >= deadline:
                break
            target = await self._first_popup_close(page)
            if target is None:
                break
            try:
                await self._click_locator(page, target, timeout_ms=CLICK_TIMEOUT_MS)
            except Exception:  # noqa: BLE001 - 关不掉就停，交给命中测试报 blocked
                break
            closed += 1
            settle = min(POPUP_CLOSE_SETTLE_S, max(deadline - loop.time(), 0.0))
            if settle > 0:
                await asyncio.sleep(settle)
        return closed

    async def _first_popup_close(self, page: CatalogPage) -> Any | None:
        """找第一个「可见且在视口内」的弹窗关闭按钮。"""
        locator = page.locator(POPUP_CLOSE_SELECTOR)
        count = await locator.count()
        viewport = _viewport_size(page)
        for index in range(min(count, POPUP_CLOSE_ATTEMPTS * 2)):
            node = locator.nth(index)
            if not await node.is_visible():
                continue
            if not _box_in_viewport(await node.bounding_box(), viewport):
                continue
            return node
        return None

    async def blocking_overlay(self, page: CatalogPage) -> Overlay | None:
        """当前是否需要人工处理的阻塞干扰层（验证码 / 课中弹题）；没有返回 None。"""
        for overlay in await self.overlays(page):
            if overlay.blocking:
                return overlay
        return None

    async def _strategy_locator(self, locator: Any, strategy: str) -> Any | None:
        """按策略取真正要点的元素：节点本身 / 标题 / 编号。"""
        if strategy in (STRATEGY_CLICK_NODE, STRATEGY_DBLCLICK_NODE):
            return locator
        selector = TITLE_SELECTOR if strategy == STRATEGY_CLICK_TITLE else ".child-sort"
        child = locator.locator(selector)
        if await child.count() == 0:
            return None
        return child.first

    async def _click_target(
        self,
        page: CatalogPage,
        target: Any,
        *,
        strategy: str,
        lesson: Lesson,
        timeout_ms: int,
    ) -> None:
        """点目标元素：优先真实鼠标事件（``isTrusted=true``），被遮住要明确报 blocked。

        ``element.click()`` 是 DOM 合成事件，真机实测会触发平台反爬（current 不动 + 整页被跳走），
        所以生产路径只在「页面没有 mouse 能力」的假页上才退化成 locator.click。
        """
        await self._scroll_into_view(target, timeout_ms)
        mouse = getattr(page, "mouse", None)
        bbox = await target.bounding_box()
        if mouse is None or bbox is None:
            # 假页 / 元素没有几何信息：退到 Playwright locator.click（它同样发真实鼠标事件）。
            await target.click(timeout=timeout_ms)
            return
        center = _box_center(bbox)
        hit = await self._hit_test(page, center, lesson.lesson_id)
        if hit is not None and not hit.get("self"):
            # 遮罩挡住（常见：提醒弹窗刚弹出来）→ 先关一次弹窗再复核。
            await self.dismiss_known_popups(page, budget_ms=CLICK_TIMEOUT_MS)
            bbox = await target.bounding_box()
            if bbox is None:
                raise WisdomActivateBlockedError(f"{strategy}: 课时节点滚出视口，点不到")
            center = _box_center(bbox)
            hit = await self._hit_test(page, center, lesson.lesson_id)
            if hit is not None and not hit.get("self"):
                tag = str(hit.get("tag") or "")
                cls = str(hit.get("cls") or "")
                raise WisdomActivateBlockedError(
                    f"{strategy}: 点击点被遮挡层挡住（<{tag}> class={cls}）"
                )
        if strategy == STRATEGY_DBLCLICK_NODE:
            await mouse.dblclick(center[0], center[1])
        else:
            await mouse.click(center[0], center[1])

    async def _scroll_into_view(self, target: Any, timeout_ms: int) -> None:
        """把节点滚进视口（滚不动不算错，交给 bounding_box 兜底）。"""
        scroller = getattr(target, "scroll_into_view_if_needed", None)
        if scroller is None:
            return
        try:
            await scroller(timeout=timeout_ms)
        except Exception:  # noqa: BLE001 - 滚动失败只在下一步体现
            return

    async def _hit_test(
        self, page: CatalogPage, point: tuple[float, float], lesson_id: str | None
    ) -> Mapping[str, object] | None:
        """问浏览器：这个坐标最上层是谁；落在目标课时节点里才算点得到。"""
        safe_id = _normalize_lesson_id(lesson_id)
        try:
            raw = await page.evaluate(HIT_TEST_JS, [point[0], point[1], safe_id])
        except Exception:  # noqa: BLE001 - 命中测试失败不阻塞点击（Playwright 自己也会校验）
            return None
        return raw if isinstance(raw, Mapping) else None

    async def _observe_activation(
        self,
        page: CatalogPage,
        lesson: Lesson,
        timeout_ms: int,
        start_url: str,
    ) -> bool:
        """点击后限时观察：current 到目标 → True；出现验证/被跳转 → 立刻 blocked。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout_ms, 0) / 1000.0
        start_is_course = _is_course_url(start_url)
        checks = 0
        while True:
            if await self.is_active(page, lesson):
                return True
            if checks % 4 == 0:
                blocking = await self.blocking_overlay(page)
                if blocking is not None:
                    raise WisdomActivateBlockedError(_describe_overlay(blocking))
                current_url = _page_url(page)
                if start_is_course and not _is_course_url(current_url):
                    host = urlsplit(current_url).hostname or "（读不到域名）"
                    raise WisdomActivateBlockedError(
                        f"点击后主框架被跳到课程域之外（{host}）：平台拦了这次点击"
                    )
            checks += 1
            remaining = deadline - loop.time()
            if remaining <= 0.0:
                return False
            await asyncio.sleep(min(ACTIVATE_POLL_MS / 1000.0, remaining))

    async def _click_locator(self, page: CatalogPage, target: Any, *, timeout_ms: int) -> None:
        """点一个 locator：有 mouse 就点中心（真实事件），否则用它自己的 click。"""
        bbox = await target.bounding_box()
        mouse = getattr(page, "mouse", None)
        if mouse is None or bbox is None:
            await target.click(timeout=timeout_ms)
            return
        center = _box_center(bbox)
        await mouse.click(center[0], center[1])

    async def progress(
        self, page: CatalogPage, lesson: Lesson | None = None
    ) -> PlatformProgress:
        """读某一课时（默认当前课时）的平台进度；读不到返回 UNAVAILABLE（不是 0）。"""
        duration_s = lesson.duration_s if lesson is not None else None
        if lesson is None:
            locator = page.locator(f"{LESSON_SELECTOR}.{CURRENT_CLASS_TOKEN}")
            if await locator.count() == 0:
                return PlatformProgress()
            node = locator.first
        else:
            node = await self._locate(page, lesson)
            if node is None:
                return PlatformProgress()
        progress_raw, complete_icon = await _read_progress_markers(node)
        percent = resolve_platform_progress(progress_raw, is_complete=complete_icon)
        if percent is None:
            return PlatformProgress(video_duration_s=duration_s)
        return PlatformProgress(
            lesson_percent=percent,
            video_duration_s=duration_s,
            source=ProgressSource.DOM,
        )

    async def _quiz_overlay(self, page: CatalogPage) -> Overlay | None:
        """用 quiz 候选快照补一条弹题干扰层（实测容器没命中时的兜底）。

        探针（:func:`core.playback.quiz.detect_quiz`）是只读 + 打标记，不点不提交，
        可以安全地在每个轮询周期调用；页面不支持 / 探测失败时返回 None（按「没弹题」继续，
        由播放层的停滞与干扰上限兜底，绝不在这里抛异常）。
        """
        try:
            info: QuizInfo | None = await detect_quiz(page)  # type: ignore[arg-type]
        except Exception as err:  # noqa: BLE001 - 弹题探测失败不能挡住目录/激活链路
            LOGGER.debug("quiz 探针失败（按无弹题继续）：%s", err)
            return None
        if info is None:
            return None
        matched = info.matched_selector or info.container_selector
        practice = "，AI 随堂练习" if info.is_ai_practice else ""
        detail = (
            f"课中弹题（{info.evidence or 'unknown'} 命中 {matched}；"
            f"题型 {info.kind.value}，选项 {len(info.options)} 个{practice}）"
        )
        return Overlay(kind=OverlayKind.QUIZ, handle=matched, detail=detail, blocking=True)

    async def overlays(self, page: CatalogPage) -> tuple[Overlay, ...]:
        """按**可见性 + 视口内**枚举已知干扰层（常驻隐藏 / 离屏预加载的不算）。

        真机坑（2026-12-15 第二轮）：``#tcaptcha_transform_dy`` 是离屏预加载的易盾容器
        （y=-1000000，尺寸 300x153），Playwright ``is_visible()`` 对它是 True——只按可见性判
        会把每门课都误报成「有验证码」，把激活直接堵死。所以再加一道「矩形与视口相交」。
        """
        found: list[Overlay] = []
        viewport = _viewport_size(page)
        for selector, kind, detail, blocking in _OVERLAY_RULES:
            locator = page.locator(selector)
            count = await locator.count()
            if count == 0:
                continue
            for index in range(min(count, _OVERLAY_SCAN_LIMIT)):
                node = locator.nth(index)
                if not await node.is_visible():
                    continue
                if not _box_in_viewport(await node.bounding_box(), viewport):
                    continue
                found.append(
                    Overlay(kind=kind, handle=selector, detail=detail, blocking=blocking)
                )
                break
        # spec 的 .topic-title 真机 0 命中（2026-12-16）：已知选择器都没抓到 QUIZ 时，
        # 用 quiz 模块的多候选探针再兜一次；已知规则已经抓到就不重复报（避免同一弹题两条）。
        if not any(overlay.kind is OverlayKind.QUIZ for overlay in found):
            quiz_overlay = await self._quiz_overlay(page)
            if quiz_overlay is not None:
                found.append(quiz_overlay)
        return tuple(found)
