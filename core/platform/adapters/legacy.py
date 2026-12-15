"""legacy —— 智慧共享课 · 旧版播放器/旧版目录（T4 空实现，T5 填）。

上游依据（``spec/selectors.yaml`` → ``catalogs.legacy``）：
* 目录 item ``.clearfix.video``；激活类 ``current_play``；完成图标 ``.time_icofinish``；
* 进度 ``.progress-num``（文本）；标题 ``#lessonOrder``；课程名 ``.source-name``。
* ``#lessonOrder`` 是 id 选择器，多课时同页可能读错，T5 要改成按行内相对选择器取。

URL 特征：上游 ``modules/lesson_navigation.py:91-96`` 没给 legacy 关键字（落到默认候选
第 2 位），这里用旧版播放器域名做**弱特征**（待实测）；识别不到时仍可靠注册表 fallback
命中，所以弱特征写错不会导致漏识别，只会影响「先试哪个」。

T5 TODO：
* ``catalog``：展开折叠目录 → 按 ``.clearfix.video`` 采标题/进度/完成图标（B3/B4）；
* ``activate``：点课时行，等 ``.current_play`` 出现（B9）；
* ``is_active``：当前行 class 做 token 匹配（避免 ``current-next`` 误判，D3/B9）；
* ``progress``：优先 ``.progress-num`` 文本，读不到回退 video.currentTime/duration；
* ``overlays``：``.studytime-div`` 学前必读弹窗（DOM 常驻 0x0，不能等可见）。
"""

from __future__ import annotations

from typing import ClassVar

from core.platform.base import BaseCourseAdapter

__all__ = ["LegacyAdapter"]


class LegacyAdapter(BaseCourseAdapter):
    """智慧共享课（旧版 split-player）适配器：只声明身份与识别特征。"""

    id: ClassVar[str] = "legacy"
    display_name: ClassVar[str] = "智慧共享课（旧版播放器/旧版目录）"
    url_hints: ClassVar[tuple[str, ...]] = ("studyh5.zhihuishu.com",)
    probe_markers: ClassVar[tuple[str, ...]] = (".clearfix.video", ".time_icofinish")
    exclusive: ClassVar[bool] = False
