"""wisdom —— 智慧共享课 · 新版目录（child-info 系，T4 空实现，T5 填）。

上游依据（``spec/selectors.yaml`` → ``catalogs.wisdom``）：
* 目录 item ``.child-info.hasvideo``；激活类见 wisdom 段（``current`` 系）；
* 进度与完成判定见上游 ``lesson_navigation.py:119-136``。
* 上游 ``tasks.py:235`` 用 ``studywisdomh5.zhihuishu.com`` 判「新版课中弹题」，
  说明新版链路的弹题宿主不同，T5 要单独处理弹题 iframe。

URL 特征：上游没给 URL 关键字（默认候选第 1 位，域名与课型对应关系待实测），
这里用新版弹题域名做**弱特征**（待实测）。

T5 TODO：
* ``catalog``：``.child-info.hasvideo`` 采课时，注意折叠目录先展开（B4）；
* ``activate``：点课时行后才出现播放器，等激活类出现；
* ``is_active``：激活类 token 匹配；
* ``progress``：平台进度长期停在 0% 时（上游 #153）必须回退播放器 currentTime；
* ``overlays``：新版课中弹题（iframe 宿主不同，需要单独的选择器组）。
"""

from __future__ import annotations

from typing import ClassVar

from core.platform.base import BaseCourseAdapter

__all__ = ["WisdomAdapter"]


class WisdomAdapter(BaseCourseAdapter):
    """智慧共享课（新版目录）适配器：只声明身份与识别特征。"""

    id: ClassVar[str] = "wisdom"
    display_name: ClassVar[str] = "智慧共享课（新版目录，child-info）"
    url_hints: ClassVar[tuple[str, ...]] = ("studywisdomh5.zhihuishu.com",)
    probe_markers: ClassVar[tuple[str, ...]] = (".child-info.hasvideo",)
    exclusive: ClassVar[bool] = False
