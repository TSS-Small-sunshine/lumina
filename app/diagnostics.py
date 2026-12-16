"""诊断包（T32）：把排查问题要用的文件打成一个 zip，**落盘前先脱敏**。

打包内容（顺序固定，便于人工核对）：

* ``environment.txt``：应用版本 / 系统 / Python / Edge 版本 / 打包清单与跳过原因；
* ``config.json``：运行配置，**密钥类字段替换成 ``***``，字符串内嵌凭据另行打码**；
* ``ai.json``：AI 配置，同样按 key + 按值双层脱敏（base_url 的 userinfo / query 也打码）；
* ``history.json``：运行历史（没跑过就跳过并记一行「不存在」）；
* ``quiz-archive.jsonl``：弹题归档（逐行过同一套 scrub 后打包）；
* ``logs/*.jsonl``：跑过才有的运行日志（逐行过同一套 scrub 后打包，绝不写原文）。

两条硬规则：

1. **绝不把密钥打进包里**：键名命中 ``api_key`` / ``token`` / ``secret`` / ``password`` /
   ``cookie`` 一类的一律替换；字符串值里内嵌的 ``Bearer <token>``、``api_key=...``、
   ``token=...``、``password=...``、URL 的 ``user:pass@`` 与 query 参数里的
   ``key`` / ``token`` / ``secret`` / ``access_token`` 也由 :func:`scrub_text` 打码；
   **日志与弹题归档逐行过同一套 scrub**；配置文件不是合法 JSON 时**整份跳过**（连原文都不写进去，
   宁可少一份材料，也不冒泄露风险）；
2. **缺文件不能把导包弄挂**：文件不存在 / 读不出来只在 ``environment.txt`` 里记一行，
   包照常产出（用户点「导出诊断包」时最不想看到的就是又一个报错弹窗）。

本模块**不 import Qt**：纯函数 + 路径参数，离屏单测直接喂 ``tmp_path``，
页面只负责选路径与提示。
"""

from __future__ import annotations

import io
import json
import logging
import os
import platform
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import unquote

from app.paths import log_dir, userdata_dir

__all__ = [
    "APP_VERSION",
    "EDGE_UNKNOWN",
    "LOG_DIR",
    "REDACTED",
    "USERDATA_DIR",
    "DiagnosticsResult",
    "DiagnosticsSources",
    "build_diagnostics_zip",
    "detect_edge_version",
    "redact_json_text",
    "redact_payload",
    "scrub_jsonl_text",
    "scrub_text",
]

LOGGER = logging.getLogger(__name__)

#: 应用版本（与「关于」页、设置页同源；诊断包里必须能看出来是哪一版出的问题）。
APP_VERSION: Final = "0.1.0"
#: 密钥字段被替换成的占位串。
REDACTED: Final = "***"
#: 探测不到 Edge 时的取值（需求：探测失败写 unknown，不写空、不写假版本）。
EDGE_UNKNOWN: Final = "unknown"

#: 运行期数据目录（``config.json`` / ``ai.json`` / ``history.json`` 都在这）。
#: 目录由 :mod:`app.paths` 统一解析（源码=仓库 ``userdata/``，打包=exe 同目录）。
USERDATA_DIR: Final = userdata_dir()
#: 运行日志目录（``RunnerWorker`` 落 JSONL 的位置；没有就跳过），与 ``userdata/`` 同级。
LOG_DIR: Final = log_dir()

#: 需要脱敏的键名（大小写不敏感；``apiKey`` / ``api-key`` 也一并覆盖）。
_SECRET_KEY_RE: Final = re.compile(
    r"(api[_-]?key|access[_-]?key|auth|secret|token|password|passwd|credential|cookie)", re.I
)
#: 版本号目录名（``143.0.3650.79``），用于挑出 Edge 的最高版本。
_VERSION_RE: Final = re.compile(r"^\d+(\.\d+)*$")
#: URL 参数里按凭据处理的参数名（小写；连字符归一成下划线后比较）。
_SENSITIVE_PARAM_NAMES: Final = frozenset(
    {
        "key",
        "api_key",
        "apikey",
        "access_key",
        "secret_key",
        "private_key",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "pwd",
        "auth",
        "authorization",
        "cookie",
        "credential",
        "credentials",
        "session",
        "sessionid",
        "session_id",
        "signature",
        "sig",
    }
)
#: 参数名包含这些片段也按凭据处理（例如 x-api-token）。
_SENSITIVE_PARAM_PARTS: Final = (
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "signature",
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "session_id",
)
#: Bearer / Basic 认证信息（已经打码成 *** 的不重复处理）。
_BEARER_RE: Final = re.compile(r"(?i)\b(Bearer|Basic)\s+(?!\*\*\*)[A-Za-z0-9._~+/=%:-]{3,}")
#: 整行认证 / Cookie 头：从冒号后到行尾全部打码（头里常带 Bearer / SESSION=...）。
_AUTH_HEADER_RE: Final = re.compile(
    r"(?im)(?P<name>\b(?:proxy-authorization|authorization|set-cookie|cookie)\b)"
    r"(?P<sep>\s*:\s*)[^\r\n]+"
)
#: URL 里的 scheme://userinfo@host（userinfo 可能是 user:pass 或 token）。
_URL_USERINFO_RE: Final = re.compile(
    r"(?P<scheme>\b[a-zA-Z][a-zA-Z0-9+.-]*://)(?P<userinfo>[^/\s@?#]+)@"
)
#: URL query / fragment 参数（name 与 value 都可能要打码）。
_QUERY_PARAM_RE: Final = re.compile(
    r"(?P<prefix>[?&#])(?P<name>[^=&#\s]+)=(?P<value>[^&#\s]*)"
)
#: 文本 / JSON 片段里的 api_key=...、"token": "..."、password: ... 等键值。
_SECRET_KV_RE: Final = re.compile(
    r"(?i)(?P<quote>[\"']?)\b(?P<name>"
    r"api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|"
    r"api[_-]?secret|client[_-]?secret|"
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"secret|token|password|passwd|pwd|credential|cookie|authorization|auth|key"
    r")\b(?P=quote)(?P<sep>\s*[:=]\s*)"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;&\]\[}{)<>]+)"
)
#: 孤立的 sk-... 密钥（没有 api_key= 前缀时也能识别）。
_SK_RE: Final = re.compile(r"\bsk-[A-Za-z0-9_-]{4,}")

def _is_secret_key(key: object) -> bool:
    """键名是不是密钥类字段（``api_key`` / ``Authorization`` 这类）。

    Args:
        key: JSON 对象的键。

    Returns:
        ``True`` 表示这个键的值必须被替换掉。
    """
    return bool(_SECRET_KEY_RE.search(str(key)))


def _is_sensitive_param(name: str) -> bool:
    """query 参数名是不是凭据类（大小写不敏感，连字符归一成下划线，支持百分号编码）。"""
    normalized = unquote(name).strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_PARAM_NAMES:
        return True
    return any(part in normalized for part in _SENSITIVE_PARAM_PARTS)


def _mask_query_param(match: re.Match[str]) -> str:
    """把敏感 query / fragment 参数的值换成 ***，其余参数原样保留。"""
    if not _is_sensitive_param(match.group("name")):
        return match.group(0)
    return f"{match.group('prefix')}{match.group('name')}={REDACTED}"


def _mask_secret_kv(match: re.Match[str]) -> str:
    """把 api_key=... 一类键值里的值换成 ***（保留键名与引号）。"""
    quote = match.group("quote")
    name = match.group("name")
    sep = match.group("sep")
    value = match.group("value")
    value_quote = value[0] if value[:1] in ("'", '"') and value[-1:] == value[:1] else ""
    masked = f"{value_quote}{REDACTED}{value_quote}" if value_quote else REDACTED
    return f"{quote}{name}{quote}{sep}{masked}"


def scrub_text(text: str) -> str:
    """对任意字符串做「内嵌凭据」脱敏（与按 key 脱敏互为补充）。

    覆盖：Bearer / Basic 认证、Authorization / Cookie 头、api_key=... / token=... /
    password=... 一类键值、URL 的 user:pass@、query / fragment 里的 key / token /
    secret / access_token 等参数，以及孤立的 sk-... 密钥。

    非凭据文本（正常中文、URL 的 host/path、普通 query 参数）原样保留；重复调用结果不变。
    """
    if not text:
        return text
    cleaned = _URL_USERINFO_RE.sub(lambda m: f"{m.group('scheme')}{REDACTED}@", text)
    cleaned = _QUERY_PARAM_RE.sub(_mask_query_param, cleaned)
    cleaned = _AUTH_HEADER_RE.sub(
        lambda m: f"{m.group('name')}{m.group('sep')}{REDACTED}", cleaned
    )
    cleaned = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", cleaned)
    cleaned = _SECRET_KV_RE.sub(_mask_secret_kv, cleaned)
    return _SK_RE.sub(REDACTED, cleaned)


def scrub_jsonl_text(text: str) -> str:
    """逐行脱敏 JSONL：合法 JSON 行按结构脱敏，其余行整行过 scrub_text。"""
    lines = text.splitlines()
    scrubbed: list[str] = []
    for line in lines:
        if not line.strip():
            scrubbed.append(line)
            continue
        try:
            data = json.loads(line)
        except ValueError:
            scrubbed.append(scrub_text(line))
        else:
            scrubbed.append(json.dumps(redact_payload(data), ensure_ascii=False))
    result = "\n".join(scrubbed)
    if text.endswith(("\n", "\r")):
        result += "\n"
    return result


def redact_payload(value: Any) -> Any:
    """递归脱敏：密钥类键的值换成 :data:`REDACTED`，任意字符串再过 :func:`scrub_text`。

    字典 / 列表都会走一遍（配置里嵌套一层 ``ai: {api_key: ...}`` 也照样挡得住）。
    字符串值里内嵌的 Bearer / api_key=... / URL 凭据等由同一套 scrub 打码。

    Args:
        value: ``json.loads`` 出来的任意结构。

    Returns:
        脱敏后的新结构（不改入参）。
    """
    if isinstance(value, Mapping):
        return {
            str(key): REDACTED if _is_secret_key(key) else redact_payload(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


def redact_json_text(text: str) -> str | None:
    """把一段 JSON 文本脱敏；不是合法 JSON 返回 ``None``（调用方据此跳过整份文件）。

    Args:
        text: 配置文件原文。

    Returns:
        缩进过的脱敏 JSON 文本；解析失败返回 ``None``。
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return json.dumps(redact_payload(data), ensure_ascii=False, indent=2) + "\n"


def _version_key(text: str) -> tuple[int, ...]:
    """版本号字符串 → 可比较的整数元组（``143.0.3650.79`` → ``(143, 0, 3650, 79)``）。"""
    return tuple(int(part) for part in text.split(".") if part.isdigit())


def detect_edge_version() -> str:
    """探测本机 Edge 版本（读安装目录的版本号子目录）；探测不到返回 ``unknown``。

    不联网、不启动进程：只看 ``Microsoft/Edge/Application`` 下形如 ``143.0.3650.79``
    的目录名，取最高那个。任何异常（目录没有读权限等）都吞掉并返回 ``unknown``。

    Returns:
        版本号字符串，或 :data:`EDGE_UNKNOWN`。
    """
    candidates: list[str] = []
    for root in (
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("LOCALAPPDATA", ""),
    ):
        if not root:
            continue
        application = Path(root) / "Microsoft" / "Edge" / "Application"
        try:
            names = [item.name for item in application.iterdir() if item.is_dir()]
        except OSError:
            continue
        candidates.extend(name for name in names if _VERSION_RE.match(name))
    if not candidates:
        return EDGE_UNKNOWN
    try:
        return max(candidates, key=_version_key)
    except ValueError:
        return EDGE_UNKNOWN


@dataclass(frozen=True, slots=True)
class DiagnosticsSources:
    """诊断包的数据源（全部可注入：测试喂 ``tmp_path``，真机走 ``userdata/``）。

    Attributes:
        config_path: 运行配置（脱敏后打包）。
        ai_config_path: AI 配置（脱敏后打包）。
        history_path: 运行历史。
        quiz_archive_path: 弹题归档。
        log_dir: 运行日志目录（里面每个 ``*.jsonl`` 都进包）。
    """

    config_path: Path | None = None
    ai_config_path: Path | None = None
    history_path: Path | None = None
    quiz_archive_path: Path | None = None
    log_dir: Path | None = None

    @classmethod
    def from_config_path(cls, config_path: Path | str | None = None) -> DiagnosticsSources:
        """按「配置文件路径」推出整套数据源（配置文件所在目录就是 userdata）。

        Args:
            config_path: 配置文件路径；``None`` 用 ``userdata/config.json``。

        Returns:
            与配置文件同目录的五个数据源。
        """
        base = Path(config_path).parent if config_path is not None else USERDATA_DIR
        return cls(
            config_path=base / "config.json",
            ai_config_path=base / "ai.json",
            history_path=base / "history.json",
            quiz_archive_path=base / "quiz-archive.jsonl",
            log_dir=LOG_DIR,
        )


@dataclass(frozen=True, slots=True)
class DiagnosticsResult:
    """一次导包的结果：写到哪里、包里有哪几个条目。

    Attributes:
        path: 落盘的 zip 路径。
        entries: zip 内的条目名（顺序与写入顺序一致，``environment.txt`` 在最前）。
    """

    path: Path
    entries: tuple[str, ...]


def _read_text(path: Path | None, notes: list[str], label: str) -> str | None:
    """读一个文本文件；不存在 / 读不出来就往 ``notes`` 记一行并返回 ``None``。"""
    if path is None:
        notes.append(f"{label}：未配置路径，已跳过")
        return None
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        notes.append(f"{label}：不存在（{path.name}），已跳过")
    except OSError as err:
        notes.append(f"{label}：读取失败（{err}），已跳过")
    return None


def _environment_text(
    entries: Mapping[str, str],
    notes: list[str],
    *,
    edge_version: str,
    now: datetime,
) -> str:
    """拼 ``environment.txt``：版本 / 系统 / Python / Edge + 打包清单 + 跳过原因。"""
    lines = [
        "拾光 Lumina 诊断包",
        f"生成时间：{now.astimezone():%Y-%m-%d %H:%M:%S}",
        f"应用版本：{APP_VERSION}",
        f"系统：{platform.platform() or EDGE_UNKNOWN}",
        f"Python：{platform.python_version()}（{platform.python_implementation()}）",
        f"编译器：{platform.python_compiler() or EDGE_UNKNOWN}",
        f"Edge：{edge_version}",
        f"工作目录：{os.getcwd()}",
        "",
        "打包内容：",
    ]
    lines.extend(f"- {name}" for name in entries)
    lines.append("")
    lines.append("附注：")
    if notes:
        lines.extend(f"- {note}" for note in notes)
    else:
        lines.append("- 无")
    return "\n".join(lines) + "\n"


def build_diagnostics_zip(
    dest: Path | str,
    sources: DiagnosticsSources | None = None,
    *,
    edge_version: str | None = None,
    now: datetime | None = None,
) -> DiagnosticsResult:
    """把数据源打成诊断包（先落临时文件再 ``replace``，半截包不会留在磁盘上）。

    Args:
        dest: 目标 zip 路径（父目录不存在会自动创建）。
        sources: 数据源；``None`` 用 ``userdata/`` 下的默认位置。
        edge_version: Edge 版本（测试注入固定值；``None`` 现场探测）。
        now: 生成时刻（测试注入固定值；``None`` 取当前时间）。

    Returns:
        :class:`DiagnosticsResult`（路径 + 条目名）。

    Raises:
        OSError: 目标路径写不进去（磁盘满 / 没权限），由页面提示用户换个位置。
    """
    target = Path(dest)
    payload = sources if sources is not None else DiagnosticsSources.from_config_path()
    moment = now if now is not None else datetime.now(UTC)
    notes: list[str] = []

    # 1) 先收内容：JSON 脱敏失败就记一行、跳过整份（不写原文）
    contents: dict[str, str] = {}
    for name, path, label in (
        ("config.json", payload.config_path, "运行配置"),
        ("ai.json", payload.ai_config_path, "AI 配置"),
        ("history.json", payload.history_path, "运行历史"),
    ):
        raw = _read_text(path, notes, label)
        if raw is None:
            continue
        redacted = redact_json_text(raw)
        if redacted is None:
            notes.append(f"{label}：不是合法 JSON，已跳过（不打包原文）")
            continue
        contents[name] = redacted
        if name != "history.json":
            notes.append(f"{label}：已脱敏（密钥字段替换成 {REDACTED}）")

    archive_text = _read_text(payload.quiz_archive_path, notes, "弹题归档")
    if archive_text is not None:
        contents["quiz-archive.jsonl"] = scrub_jsonl_text(archive_text)
        notes.append("弹题归档：已逐行脱敏后打包")

    if payload.log_dir is not None:
        try:
            logs = sorted(payload.log_dir.glob("*.jsonl"))
        except OSError as err:
            logs = []
            notes.append(f"运行日志：目录读取失败（{err}），已跳过")
        if not logs:
            notes.append("运行日志：还没有日志文件，已跳过")
        for log_path in logs:
            log_text = _read_text(log_path, notes, f"运行日志 {log_path.name}")
            if log_text is not None:
                contents[f"logs/{log_path.name}"] = scrub_jsonl_text(log_text)
        if logs:
            notes.append("运行日志：已逐行脱敏后打包")

    # 2) environment.txt 放最前面（解压后第一眼看到「这是什么、缺了什么」）
    versions = edge_version if edge_version is not None else detect_edge_version()
    names = ["environment.txt", *contents]
    environment = _environment_text(
        {name: contents[name] for name in contents}, notes, edge_version=versions, now=moment
    )
    environment = scrub_text(environment)

    # 3) 写临时文件再替换：导出中断不会留下半个包
    tmp_path = target.with_name(f"{target.name}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("environment.txt", environment)
            for name in contents:
                archive.writestr(name, contents[name])
        tmp_path.write_bytes(buffer.getvalue())
        tmp_path.replace(target)
    except OSError as err:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            LOGGER.warning("清理临时诊断包失败：%s", tmp_path)
        LOGGER.warning("导出诊断包失败（%s）：%s", target, err)
        raise
    LOGGER.info("诊断包已导出：%s（%d 个条目）", target, len(names))
    return DiagnosticsResult(path=target, entries=tuple(names))
