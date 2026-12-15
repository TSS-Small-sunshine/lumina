"""fusion —— 融合共享课（两级/三级目录 + AI 随堂练习，T4 空实现，T5 填）。

上游依据（``spec/selectors.yaml`` → ``catalogs.fusion``）：
* item ``.chapter-item`` 是**小节容器**，真正的课时行是 ``.chapter-content-second``；
  激活类 ``current``、完成图标 ``.finish-icon``、进度 ``.el-progress`` 的 aria-valuenow；
* 上游已知缺陷（本项目必须修）：
  - 聚合完成度误判：小节内任一子课时完成就整节判 100%（上游 #190/#191）；
  - 层级错位：点容器几何中心会落到节标题，三级目录点不中课时（上游 #193）；
  - SPA 切课复用同一 video 标签，旧课时 duration 残留（上游 #193/#194）。

URL 特征：``fusioncourseh5``（上游 ``lesson_navigation.py:94-95`` 明确）。
但真实融合课链接多为 ``wisdom-mooc.zhihuishu.com/study/index``，不含该关键字，
so 注册表中还要靠探测标记 ``.chapter-item`` 兜住（上游 #158/#166/#193）。

T5 TODO：
* ``catalog``：同时覆盖两级/三级目录（``.chapter-item:not(:has(.chapter-content-second))``
  与 ``.chapter-content-second``），按子课时逐条采进度，不要聚合到容器；
* ``activate``：点真正的课时行而不是容器；
* ``progress``：优先 aria-valuenow，切课后必须重置 duration 缓存；
* ``overlays``：AI 随堂练习弹窗（提交失败会常驻，不能重置停滞计时，上游挂起根因）。
"""

from __future__ import annotations

from typing import ClassVar

from core.platform.base import BaseCourseAdapter

__all__ = ["FusionAdapter"]


class FusionAdapter(BaseCourseAdapter):
    """融合共享课适配器：只声明身份与识别特征。"""

    id: ClassVar[str] = "fusion"
    display_name: ClassVar[str] = "融合共享课（新版融合页）"
    url_hints: ClassVar[tuple[str, ...]] = ("fusioncourseh5",)
    probe_markers: ClassVar[tuple[str, ...]] = (".chapter-item", ".chapter-content-second")
    exclusive: ClassVar[bool] = False
