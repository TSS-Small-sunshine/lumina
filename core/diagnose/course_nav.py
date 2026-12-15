"""课程页导航校验（纯函数）：判断一次跳转是否真的进了课程/播放页。

2026-12-15 真机事故：``probe_catalog.py --url <课程页>`` 打开课程页时 URL 是
``wisdom-mooc.zhihuishu.com/study/index?...``，控制台也打印了「当前页面：wisdom-mooc」，
但 20 秒后写快照时页面已经退回 ``onlineweb.zhihuishu.com/onlinestuh5``（学生首页），
于是 5 类课型全 0 命中、快照是首页 —— 探测白跑一轮。

本模块把「页面到底在哪」变成一个可断言的三态结论，供探测 CLI 在点击/跳转后校验：

* :class:`NavVerdict` —— ``course`` / ``home`` / ``login`` / ``platform-other`` / ``foreign`` / ``unknown``；
* :func:`classify_course_nav` —— 只看 URL hostname + path，返回 ``(结论, 依据)``；
* :class:`NavAttempt` —— 每次尝试的 URL、耗时、结论，最终写进 ``catalog.json``
  （用户能看到「第几次、停在哪个页面、为什么不算进入成功」）。

2026-12-15 第二轮真机事故：选中共享课「舌尖上的云南」后连续 3 次点卡片都没有离开
首页（每次约 15s）——点击可能开新标签页，也可能点错了元素。本模块因此再加一层
「进课策略」词汇表（:data:`CLICK_STRATEGIES` / :func:`strategy_plan` /
:func:`describe_strategies`）：探测 CLI 按「点课程名 → 悬停后点继续学习 → 双击封面 →
直跳 fromUrl 入口」退避，每条策略的结论都进 ``navigation.attempts`` 的 ``strategy`` 字段。

判据来自 ``_方案/spec/auth.md``：登录域是 ``login.`` / ``passport.``；学生首页是
``onlineweb.zhihuishu.com``（qiankun 壳，路径 ``/onlinestuh5``）。课程/播放域是
``wisdom-mooc`` / ``studywisdomh5`` / ``studyvideoh5`` / ``fusioncourseh5`` / ``hike``，
其余 ``*.zhihuishu.com`` 归 ``platform-other``（不当作进入成功，避免把成绩/问答页当课程页）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final
from urllib.parse import urlsplit

from core.auth import LOGIN_HOSTS
from core.diagnose.snapshot import redact_url

__all__ = [
    "CLICK_STRATEGIES",
    "COURSE_HOSTS",
    "COURSE_HOST_PREFIXES",
    "HOME_HOSTS",
    "STRATEGY_CLICK_NAME",
    "STRATEGY_DBLCLICK_COVER",
    "STRATEGY_GOTO_ENTRY",
    "STRATEGY_GOTO_URL",
    "STRATEGY_HOVER_BUTTON",
    "STRATEGY_LABELS",
    "NavAttempt",
    "NavVerdict",
    "card_selector",
    "classify_course_nav",
    "describe_strategies",
    "describe_strategy",
    "describe_verdict",
    "is_course_url",
    "strategy_plan",
    "summarize_attempts",
]

#: 学生端首页域（qiankun 壳；落到这里说明被弹回首页）。
HOME_HOSTS: Final = frozenset({"onlineweb.zhihuishu.com", "onlinestuh5.zhihuishu.com"})
#: 已知课程/播放域（spec selectors.yaml + 2026-12-15 真机 URL）。
COURSE_HOSTS: Final = frozenset(
    {
        "wisdom-mooc.zhihuishu.com",
        "studywisdomh5.zhihuishu.com",
        "studyvideoh5.zhihuishu.com",
        "fusioncourseh5.zhihuishu.com",
        "hike.zhihuishu.com",
    }
)
#: 平台改版后可能出现的新课程子域：按前缀认（宁可放宽课程域，也不把首页/登录域放进来）。
COURSE_HOST_PREFIXES: Final = (
    "wisdom-mooc.",
    "studywisdom",
    "studyvideo",
    "fusioncourse",
    "hike.",
    "study.",
    "course.",
    "mooc.",
)


#: 「进入课程」的点击策略 id（catalog.json 的 strategy 字段用这些值；顺序即退避顺序）。
STRATEGY_CLICK_NAME: Final = "click-name"
STRATEGY_HOVER_BUTTON: Final = "hover-button"
STRATEGY_DBLCLICK_COVER: Final = "dblclick-cover"
STRATEGY_GOTO_ENTRY: Final = "goto-entry-url"
STRATEGY_GOTO_URL: Final = "goto-url"

#: 从首页进入课程的策略清单（由 :func:`strategy_plan` 按卡片能力裁剪）。
CLICK_STRATEGIES: Final = (
    STRATEGY_CLICK_NAME,
    STRATEGY_HOVER_BUTTON,
    STRATEGY_DBLCLICK_COVER,
    STRATEGY_GOTO_ENTRY,
)

#: 策略 id → 人话（CLI 输出 / 失败原因 / catalog.json）。
STRATEGY_LABELS: Final = {
    STRATEGY_CLICK_NAME: "点课程名文本（现状）",
    STRATEGY_HOVER_BUTTON: "悬停课程卡后点「继续学习/进入课程」按钮",
    STRATEGY_DBLCLICK_COVER: "双击课程封面图",
    STRATEGY_GOTO_ENTRY: "直接打开卡片里的学习页入口（href 的 fromUrl）",
    STRATEGY_GOTO_URL: "直连课程页 URL",
}

class NavVerdict(StrEnum):
    """页面落在哪里的六档结论。"""

    COURSE = "course"
    HOME = "home"
    LOGIN = "login"
    PLATFORM_OTHER = "platform-other"
    FOREIGN = "foreign"
    UNKNOWN = "unknown"


def describe_verdict(verdict: NavVerdict) -> str:
    """把结论翻成人话（CLI 输出 / catalog.json 依据）。"""
    return {
        NavVerdict.COURSE: "已进入课程/播放域",
        NavVerdict.HOME: "还在学生首页（被弹回）",
        NavVerdict.LOGIN: "停在登录域（登录态失效）",
        NavVerdict.PLATFORM_OTHER: "在智慧树其他页面（不是课程页）",
        NavVerdict.FOREIGN: "不在智慧树体系（域名不对）",
        NavVerdict.UNKNOWN: "URL 为空或解析不了",
    }[verdict]


def classify_course_nav(url: str) -> tuple[NavVerdict, str]:
    """只按 URL 判断是否进入了课程/播放页，返回 ``(结论, 依据)``。

    Args:
        url: 待判定的页面 URL（可已脱敏，判定只看 host/path）。

    Returns:
        ``(NavVerdict, 中文依据)``。空 URL / 解析失败 → ``unknown``，
        登录域 → ``login``，学生首页 → ``home``，已知/疑似课程子域 → ``course``，
        其他智慧树子域 → ``platform-other``，非智慧树 → ``foreign``。
    """
    raw = (url or "").strip()
    if not raw:
        return NavVerdict.UNKNOWN, "页面 URL 为空（可能还在导航或标签页已关闭）"
    try:
        parts = urlsplit(raw)
    except ValueError:
        return NavVerdict.UNKNOWN, f"URL 解析失败：{redact_url(raw)}"
    host = (parts.hostname or "").lower()
    if not host:
        return NavVerdict.UNKNOWN, f"URL 里解析不出域名：{redact_url(raw)}"
    if host in LOGIN_HOSTS:
        return NavVerdict.LOGIN, f"被重定向到登录域 {host}"
    if host in HOME_HOSTS:
        if host == "onlineweb.zhihuishu.com" and "/onlinestuh5" in parts.path:
            return NavVerdict.HOME, f"停在学生首页 {host}{parts.path}"
        return NavVerdict.HOME, f"停在学生端壳页面 {host}"
    if host in COURSE_HOSTS or any(host.startswith(prefix) for prefix in COURSE_HOST_PREFIXES):
        return NavVerdict.COURSE, f"课程/播放域 {host}{parts.path}"
    if host == "zhihuishu.com" or host.endswith(".zhihuishu.com"):
        return NavVerdict.PLATFORM_OTHER, f"智慧树其他页面 {host}{parts.path}（不是课程页）"
    return NavVerdict.FOREIGN, f"域名不在智慧树体系（{host}）"


def is_course_url(url: str) -> bool:
    """便捷判定：是否已进入课程/播放域。"""
    return classify_course_nav(url)[0] is NavVerdict.COURSE


def card_selector(index: int) -> str:
    """课程卡的稳定定位（COURSE_LIST_JS 会给每张卡打 data-lumina-card 标记）。"""
    return f'[data-lumina-card="{index}"]'


def strategy_plan(has_entry_url: bool) -> tuple[str, ...]:
    """按卡片能力给出本次的点击策略顺序（没有入口链接就不排 goto-entry-url）。"""
    plan = tuple(item for item in CLICK_STRATEGIES if item != STRATEGY_GOTO_ENTRY)
    if has_entry_url:
        plan = (*plan, STRATEGY_GOTO_ENTRY)
    return plan


def describe_strategy(strategy: str) -> str:
    """把策略 id 翻成人话（未知策略原样返回）。"""
    return STRATEGY_LABELS.get(strategy, f"未知策略 {strategy}")


def describe_strategies(strategies: Sequence[str]) -> str:
    """把策略清单压成一行（CLI 输出 / 失败原因里给用户看的「尝试了哪些策略」）。"""
    if not strategies:
        return "（没有可用策略）"
    return "；".join(
        f"{index}. {strategy}（{describe_strategy(strategy)}）"
        for index, strategy in enumerate(strategies, start=1)
    )


@dataclass(frozen=True, slots=True)
class NavAttempt:
    """一次「进入课程页」尝试的完整证据。

    Attributes:
        attempt: 第几次尝试（1 起）。
        action: 做了什么（``click`` / ``hover`` / ``dblclick`` / ``goto-entry-url`` / ``goto-url``）。
        strategy: 用的哪种策略（与 ``CLICK_STRATEGIES`` 对齐；直连模式是 ``goto-url``）。
        url: 尝试结束时的页面 URL（写盘前脱敏）。
        elapsed_ms: 本次耗时（毫秒）。
        verdict: 导航校验结论。
        evidence: 判定依据（人话）。
        held_ms: 进入成功后又观察留住了多久（毫秒）；未成功为 0。
        detail: 附加说明（点击失败原因等）。
        new_page: 这次尝试有没有弹出新标签页（浏览器双跳转证据）。
    """

    attempt: int
    action: str
    url: str
    elapsed_ms: int
    verdict: NavVerdict
    evidence: str
    strategy: str = ""
    held_ms: int = 0
    detail: str | None = None
    new_page: bool = False

    @property
    def succeeded(self) -> bool:
        """是否算「进入课程页并稳住」。"""
        return self.verdict is NavVerdict.COURSE

    def to_json(self) -> dict[str, Any]:
        """JSON 视图（URL 已脱敏）。"""
        return {
            "attempt": self.attempt,
            "action": self.action,
            "strategy": self.strategy or self.action,
            "url": redact_url(self.url),
            "elapsed_ms": self.elapsed_ms,
            "verdict": self.verdict.value,
            "evidence": self.evidence,
            "held_ms": self.held_ms,
            "detail": self.detail,
            "new_page": self.new_page,
        }


def summarize_attempts(attempts: list[NavAttempt] | tuple[NavAttempt, ...]) -> str:
    """把尝试列表压成一行 CLI 摘要（给人看的失败原因）。"""
    if not attempts:
        return "没有任何导航尝试"
    lines = []
    for item in attempts:
        where = redact_url(item.url) or "未知地址"
        label = item.strategy or item.action
        lines.append(
            f"#{item.attempt} {label} → {item.verdict.value}（{item.elapsed_ms}ms）"
            f" @ {where}：{item.evidence}"
        )
    return "；".join(lines)
