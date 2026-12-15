"""hike —— hike.zhihuishu.com 课程（T4 空实现，T5 填）。

上游依据（``spec/selectors.yaml`` → ``catalogs.hike``）：
* 目录 item ``.file-item``；激活类 ``active``；完成图标 ``.icon-finish``；
* 进度 ``.rate``（文本）；标题 ``span[title]``；课程名 ``.course-name``。
* 上游把 hike 页面的 JS 整体禁用（``utils.py:181-189``），弹窗清理/调速/静音只剩
  video 轮询；本项目 T5 要按能力探针决定是否允许 evaluate（不要一刀切禁用）。

URL 特征：``hike.zhihuishu.com``（上游 ``lesson_navigation.py:92-93`` 明确），
且命中后**不降级**其它课型（``exclusive = True``）。

T5 TODO：
* ``catalog``：``.file-item`` 采课时；
* ``activate``：点课时行，等 ``active`` 类；
* ``is_active``：token 匹配 ``active``；
* ``progress``：``.rate`` 文本要校验百分号格式，格式异常返回 None 而不是 0；
* ``overlays``：题目作答上游直接放弃，T5 至少留一条 warn 事件。
"""

from __future__ import annotations

from typing import ClassVar

from core.platform.base import BaseCourseAdapter

__all__ = ["HikeAdapter"]


class HikeAdapter(BaseCourseAdapter):
    """hike 课适配器：只声明身份与识别特征。"""

    id: ClassVar[str] = "hike"
    display_name: ClassVar[str] = "hike 课程（hike.zhihuishu.com）"
    url_hints: ClassVar[tuple[str, ...]] = ("hike.zhihuishu.com",)
    probe_markers: ClassVar[tuple[str, ...]] = (".file-item", ".icon-finish")
    exclusive: ClassVar[bool] = True
