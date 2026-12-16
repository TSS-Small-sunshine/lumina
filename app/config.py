"""应用配置：``userdata/config.json`` 的读写（设置页写、运行页读，唯一汇合点）。

为什么单开一个模块：设置页（写）和运行页（点「开始」时读）都要这份配置。让两个页面
互相引用会把 UI 装配拧在一起；落盘文件是干净接口，也方便测试注入临时路径。

配置项（需求 T25「运行」分组）：

* ``course_url``：课程播放页链接（默认填 2026-12-16 真机验收那条智慧共享课）；
* ``rate``：倍速 1.0~1.8（默认 1.5，与 ``tools/learn_course.py`` 的 ``DEFAULT_RATE`` 一致；
  平台进度按墙钟计，再高不会更省时间，反而更容易把回退预算打爆）；
* ``mode``：``learn``（学习，只跑待学课时）/ ``review``（复习，全量重跑）；
* ``max_lessons``：单次最多跑几节（0 = 不限）；
* ``mute``：静音（顺手接上设置页「播放」分组的静音开关，默认开）。

读取策略：**任何**异常（文件不存在 / JSON 坏了 / 字段类型不对 / 越界）都退回默认值，
绝不让一个手改坏的配置文件把界面拦在启动阶段（需求：读取失败用默认值）。
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from app.paths import userdata_dir

__all__ = [
    "CONFIG_PATH",
    "DEFAULT_COURSE_URL",
    "DEFAULT_RATE",
    "MAX_RATE",
    "MIN_RATE",
    "MODE_LEARN",
    "MODE_REVIEW",
    "MODES",
    "AppConfig",
    "load_config",
    "resolve_config_path",
    "save_config",
]

LOGGER = logging.getLogger(__name__)

#: 默认配置文件（``userdata/`` 在 .gitignore 里，属于运行期数据）。目录由
#: :mod:`app.paths` 统一解析：源码运行=仓库下 ``userdata/``；打包后=exe 同目录
#: ``userdata/``（只读安装目录回落 ``%LOCALAPPDATA%\\Lumina\\userdata``）。
CONFIG_PATH: Final = userdata_dir() / "config.json"

#: 默认课程链接：2026-12-16 真机验收用的智慧共享课播放页（需求 B1：v0.1 手动粘贴）。
DEFAULT_COURSE_URL: Final = (
    "https://studywisdomh5.zhihuishu.com/study/index"
    "?recruitAndCourseId=4e5a515941514859454a58585c4159465f"
)

#: 默认倍速（1.5）。
DEFAULT_RATE: Final = 1.5
#: 倍速下限 / 上限（与设置页「运行」分组的滑块范围一致；平台上限 1.8）。
MIN_RATE: Final = 1.0
MAX_RATE: Final = 1.8

MODE_LEARN: Final = "learn"
MODE_REVIEW: Final = "review"
MODES: Final = (MODE_LEARN, MODE_REVIEW)


def resolve_config_path(path: Path | str | None = None) -> Path:
    """配置文件路径：显式传入优先（测试注入临时文件），否则用户数据目录里的默认位置。"""
    if path is None:
        return CONFIG_PATH
    return path if isinstance(path, Path) else Path(str(path))


def normalize_rate(value: object) -> float:
    """把任意输入收成合法倍速：非数字 / 非有限值回默认，越界夹到 1.0~1.8。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return DEFAULT_RATE
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return DEFAULT_RATE
    if not math.isfinite(rate):
        return DEFAULT_RATE
    return min(max(rate, MIN_RATE), MAX_RATE)


def normalize_mode(value: object) -> str:
    """模式只认 ``learn`` / ``review``，其它值（含大小写混写）回默认学习模式。"""
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode in MODES:
            return mode
    return MODE_LEARN


def normalize_max_lessons(value: object) -> int:
    """单次最多课时数：0 = 不限；负数 / 非整数回 0。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        lessons = int(value)
    except (TypeError, ValueError):
        return 0
    return max(lessons, 0)


def normalize_course_url(value: object) -> str:
    """课程链接：只接受非空 http(s) 文本，其它情况用默认链接。"""
    if not isinstance(value, str):
        return DEFAULT_COURSE_URL
    url = value.strip()
    if not url.lower().startswith(("http://", "https://")):
        return DEFAULT_COURSE_URL
    return url


@dataclass(frozen=True, slots=True)
class AppConfig:
    """一份完整的应用配置（字段即 ``userdata/config.json`` 的键）。

    构造时就做归一化（:meth:`__post_init__`），所以代码里拿到的永远是合法值，
    不需要在每个使用点再判一次。
    """

    course_url: str = DEFAULT_COURSE_URL
    rate: float = DEFAULT_RATE
    mode: str = MODE_LEARN
    max_lessons: int = 0
    mute: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "course_url", normalize_course_url(self.course_url))
        object.__setattr__(self, "rate", normalize_rate(self.rate))
        object.__setattr__(self, "mode", normalize_mode(self.mode))
        object.__setattr__(self, "max_lessons", normalize_max_lessons(self.max_lessons))
        object.__setattr__(self, "mute", bool(self.mute))

    @property
    def is_review(self) -> bool:
        """是否复习模式（复习=全量重跑）。"""
        return self.mode == MODE_REVIEW

    def to_dict(self) -> dict[str, Any]:
        """落盘用的字典（键序固定，方便人肉查看与 diff）。"""
        return {
            "course_url": self.course_url,
            "rate": round(self.rate, 2),
            "mode": self.mode,
            "max_lessons": self.max_lessons,
            "mute": self.mute,
        }

    @classmethod
    def from_dict(cls, raw: object) -> AppConfig:
        """从任意 JSON 值还原配置：只读认识的键，类型/越界一律靠归一化兜底。"""
        data = raw if isinstance(raw, dict) else {}
        return cls(
            course_url=data.get("course_url", DEFAULT_COURSE_URL),
            rate=data.get("rate", DEFAULT_RATE),
            mode=data.get("mode", MODE_LEARN),
            max_lessons=data.get("max_lessons", 0),
            mute=data.get("mute", True),
        )


def load_config(path: Path | str | None = None) -> AppConfig:
    """读配置；文件缺失 / 损坏 / 字段非法都回默认值，**从不抛异常**。"""
    target = resolve_config_path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return AppConfig()
    except (OSError, ValueError) as err:
        LOGGER.warning("配置文件读取失败，改用默认值（%s）：%s", target, err)
        return AppConfig()
    return AppConfig.from_dict(raw)


def save_config(config: AppConfig, path: Path | str | None = None) -> bool:
    """原子写配置（先写临时文件再 replace）；失败只警告并返回 ``False``。"""
    target = resolve_config_path(path)
    payload = json.dumps(config.to_dict(), ensure_ascii=False, indent=2) + "\n"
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
        LOGGER.warning("配置文件写入失败（%s）：%s", target, err)
        return False
    return True
