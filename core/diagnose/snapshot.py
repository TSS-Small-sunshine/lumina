"""页面快照：HTML + 截图 + meta.json（脱敏），供离线回归与诊断包（需求 G3/G7）。

M0 的用途：第一次真机探测课程页时，把「页面长什么样」完整落盘，离开网络也能回放：

* ``page.html`` —— 目录 DOM 原始内容（可选去脚本化后归档，供 ``set_content`` 离线跑选择器）；
* ``page.png`` —— 可视区域截图（全页）；
* ``meta.json`` —— 时间 / URL / UA / 浏览器版本 / 视口 / 选择器命中统计 / 备注。

**脱敏是硬要求**（需求 I2）：

* 只把 URL 里**疑似 token 的 query 值**换成 ``REDACTED``，路径和普通参数原样保留，
  这样诊断包能安全外发、又不丢排障信息；
* 不落 cookie、不落账号密码；调用方传进来的 ``note`` 由调用方自己保证不含凭证。
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import unquote, urlsplit, urlunsplit

__all__ = [
    "MASK",
    "Snapshot",
    "SnapshotError",
    "capture",
    "count_selector_hits",
    "is_sensitive_param",
    "normalize_selectors",
    "redact_params",
    "redact_url",
    "strip_scripts_from_html",
]

#: 敏感值的替换文本（纯字母，不会被 URL 编码成 ``%2A``，日志里一眼能看懂）。
MASK: Final = "REDACTED"

#: 参数名里出现这些片段就当成凭证类字段（auth.md A6 / 需求 I2）。
_SENSITIVE_PARAM_RE: Final = re.compile(
    r"token|auth|session|sessid|jsessionid|ticket|signature|secret|passw|pwd|"
    r"credential|cookie|access_?key|api_?key",
    re.IGNORECASE,
)
#: 名字太短、只能精确匹配的凭证字段（避免 ``key`` 命中 ``hotkey`` 之类）。
_SENSITIVE_EXACT: Final = frozenset({"sign", "sig", "sid", "key"})

_SCRIPT_TAG_RE: Final = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_INLINE_HANDLER_RE: Final = re.compile(r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.IGNORECASE)


class SnapshotError(RuntimeError):
    """快照落盘失败（页面已关闭、写盘无权限等）。"""


def is_sensitive_param(name: str) -> bool:
    """参数名是否疑似凭证（token / auth / session / ticket / sign / key ...）。"""
    lowered = name.strip().lower()
    if not lowered:
        return False
    if lowered in _SENSITIVE_EXACT:
        return True
    return bool(_SENSITIVE_PARAM_RE.search(lowered))


def redact_params(query: str) -> str:
    """把 query 串里的凭证类参数值换成 ``REDACTED``，其余原样保留。

    * 保持参数顺序；
    * 有值的敏感参数一律打码（不看值的格式），避免「以为不是 token」的漏网；
    * 无值参数（``?debug``）保持无值。
    """
    if not query:
        return ""
    chunks: list[str] = []
    for chunk in query.split("&"):
        if not chunk:
            chunks.append(chunk)
            continue
        key, separator, _value = chunk.partition("=")
        if is_sensitive_param(unquote(key)):
            chunks.append(f"{key}={MASK}" if separator else key)
        else:
            chunks.append(chunk)
    return "&".join(chunks)


def redact_url(url: str) -> str:
    """URL 脱敏：只打码凭证类 query/fragment 值 + netloc 里的密码部分。

    >>> redact_url("https://x.com/a?courseId=1&token=abc#/play")
    'https://x.com/a?courseId=1&token=REDACTED#/play'

    解析失败的 URL 原样返回（宁可少打码，也不能因为脱敏让诊断流程崩掉）。
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, _, host = netloc.rpartition("@")
        if ":" in userinfo:
            user, _, _secret = userinfo.partition(":")
            netloc = f"{user}:{MASK}@{host}"
    query = redact_params(parts.query)
    fragment = parts.fragment
    if fragment and "=" in fragment:
        fragment = redact_params(fragment)
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def strip_scripts_from_html(html: str) -> str:
    """去掉 ``<script>`` 标签与行内 ``on*`` 事件属性（可选归档形态）。"""
    without_scripts = _SCRIPT_TAG_RE.sub("<!-- script removed by lumina snapshot -->", html)
    return _INLINE_HANDLER_RE.sub("", without_scripts)


def normalize_selectors(
    selectors: Mapping[str, str] | Sequence[str] | None,
) -> dict[str, str]:
    """把 ``{名字: 选择器}`` 或 ``[选择器, ...]`` 统一成 ``{名字: 选择器}``。"""
    if selectors is None:
        return {}
    if isinstance(selectors, Mapping):
        return {str(name): str(selector) for name, selector in selectors.items()}
    return {str(selector): str(selector) for selector in selectors}


async def count_selector_hits(
    page: object,
    selectors: Mapping[str, str],
) -> tuple[dict[str, int], list[str]]:
    """统计每个选择器的命中数：``(命中数, 警告列表)``，失败记 ``-1``。

    页面对象没有 ``locator``（纯单测桩）时直接跳过，不失败。
    """
    hits: dict[str, int] = {}
    warnings: list[str] = []
    locator_factory = getattr(page, "locator", None)
    if locator_factory is None:
        if selectors:
            warnings.append("页面对象不支持 locator，跳过选择器命中统计")
        return hits, warnings
    for name, selector in selectors.items():
        try:
            locator = locator_factory(selector)
            hits[name] = int(await locator.count())
        except Exception as err:
            hits[name] = -1
            warnings.append(f"统计选择器 {name}（{selector}）失败：{type(err).__name__}: {err}")
    return hits, warnings


def _read_url(page: object) -> str:
    try:
        return str(getattr(page, "url", "") or "").strip()
    except Exception:
        return ""


async def _maybe_call(page: object, method_name: str, *args: object) -> object | None:
    """调用页面上的可选方法（不存在/抛错都返回 ``None``），保持快照尽力而为。"""
    method = getattr(page, method_name, None)
    if method is None:
        return None
    try:
        result = method(*args)
        if inspect.isawaitable(result):
            result = await result
    except Exception:
        return None
    return result


def _read_viewport(page: object) -> dict[str, int] | None:
    try:
        size = getattr(page, "viewport_size", None)
    except Exception:
        return None
    if not isinstance(size, Mapping):
        return None
    width, height = size.get("width"), size.get("height")
    if not isinstance(width, int) or not isinstance(height, int):
        return None
    return {"width": width, "height": height}


@dataclass(frozen=True, slots=True)
class Snapshot:
    """一次快照的产物路径与 meta 内容。"""

    out_dir: Path
    html_path: Path
    screenshot_path: Path | None
    meta_path: Path
    meta: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


async def capture(
    page: object,
    out_dir: str | Path,
    note: str = "",
    *,
    selectors: Mapping[str, str] | Sequence[str] | None = None,
    browser_version: str | None = None,
    strip_scripts: bool = False,
    screenshot: bool = True,
    stem: str = "page",
    url_override: str | None = None,
) -> Snapshot:
    """把当前页面落成 ``page.html`` + ``page.png`` + ``meta.json``。

    Args:
        page: Playwright ``Page``（单测可传最小桩）。
        out_dir: 输出目录（不存在会创建）。
        note: 备注，写进 meta（调用方保证不含凭证）。
        selectors: 要统计命中数的选择器：``{名字: 选择器}`` 或选择器列表。
        browser_version: 浏览器版本（来自 :class:`core.session.BrowserSession`）。
        strip_scripts: 是否去掉 ``<script>`` 后再归档 HTML（默认保留原始 DOM）。
        screenshot: 是否截图（页面关闭/截图失败只记警告，不让快照失败）。
        stem: 文件名主干（默认 ``page`` → page.html/page.png/meta.json；
            传 ``homepage`` → homepage.html/homepage.png/homepage.meta.json，
            供一次探测里分别落首页与课程页快照）。
        url_override: 写进 meta 的 URL（拷帧快照时传 frame.url；默认读页面 URL）。

    Raises:
        SnapshotError: 拿不到页面 HTML（页面已关闭等），此时没有归档价值。
    """
    target = Path(out_dir).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    stem_text = (stem or "page").strip() or "page"
    html_path = target / f"{stem_text}.html"
    screenshot_path: Path | None = target / f"{stem_text}.png" if screenshot else None
    meta_path = target / ("meta.json" if stem_text == "page" else f"{stem_text}.meta.json")

    try:
        html = await page.content()  # type: ignore[attr-defined]
    except Exception as err:
        raise SnapshotError(f"读取页面 HTML 失败：{type(err).__name__}: {err}") from err
    if strip_scripts:
        html = strip_scripts_from_html(html)
    html_path.write_text(html, encoding="utf-8")

    warnings: list[str] = []
    saved_screenshot: Path | None = None
    if screenshot_path is not None:
        try:
            await page.screenshot(path=str(screenshot_path), full_page=True)  # type: ignore[attr-defined]
            saved_screenshot = screenshot_path
        except Exception as err:
            warnings.append(f"截图失败：{type(err).__name__}: {err}")
            screenshot_path = None

    hit_map, hit_warnings = await count_selector_hits(page, normalize_selectors(selectors))
    warnings.extend(hit_warnings)

    title = await _maybe_call(page, "title")
    user_agent = await _maybe_call(page, "evaluate", "() => navigator.userAgent")
    meta: dict[str, Any] = {
        "schema": "lumina.snapshot/1",
        "captured_at": datetime.now(UTC).isoformat(),
        "note": note,
        "stem": stem_text,
        "url": redact_url(url_override or _read_url(page)),
        "title": str(title) if title is not None else None,
        "user_agent": str(user_agent) if user_agent is not None else None,
        "browser_version": browser_version,
        "viewport": _read_viewport(page),
        "selector_hits": hit_map,
        "files": {
            "html": html_path.name,
            "screenshot": saved_screenshot.name if saved_screenshot else None,
        },
        "warnings": list(warnings),
    }
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return Snapshot(
        out_dir=target,
        html_path=html_path,
        screenshot_path=saved_screenshot,
        meta_path=meta_path,
        meta=meta,
        warnings=tuple(warnings),
    )
