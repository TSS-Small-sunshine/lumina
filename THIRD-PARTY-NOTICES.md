# 第三方组件与许可（THIRD-PARTY NOTICES）

拾光 Lumina 本体以 **GPL-3.0-or-later** 发布。下列第三方组件随项目使用，各自的许可与义务如下。
分发二进制时，请连同本文件、`LICENSE` 与对应源码一并提供。

## 运行时依赖

| 组件 | 版本 | 许可 | 义务 / 说明 |
| --- | --- | --- | --- |
| **PySide6**（Qt for Python） | 6.11.2 | **LGPL-3.0** | 必须动态链接、允许用户替换 Qt 库、随包提供 LGPL 全文与获取源码的途径。本项目使用 PyInstaller **onedir**（非 onefile）以满足「可替换」要求 |
| **PySide6-Fluent-Widgets**（qfluentwidgets） | 1.11.3 | **GPL-3.0** | 本项目选择 GPLv3 的直接原因；包含其内置 Fluent 图标资源 |
| PySideSix-Frameless-Window | 0.8.1 | LGPL-3.0 | 无边框窗口 / Mica 效果 |
| **Playwright**（Python） | 1.66.0 | Apache-2.0 | 仅驱动用户系统已安装的 Edge/Chrome，**不随包分发浏览器内核** |
| pydantic / pydantic-core | 2.14.4 | MIT | 配置与事件模型校验 |
| httpx | 0.29.0 | BSD-3-Clause | HTTP 客户端 |
| Pillow | 13.0.0 | MIT-CMU | 图像处理（滑块） |
| tenacity | 9.2.1 | Apache-2.0 | 重试与退避 |
| pywin32 | 312 | PSF-2.0 | Windows 平台集成 |
| CPython | 3.12.x | PSF-2.0 | 运行时（打包时内嵌） |

## 开发依赖（不随产品分发）

| 组件 | 许可 |
| --- | --- |
| pytest / pytest-asyncio / pytest-qt | MIT |
| ruff | MIT |
| uv | Apache-2.0 / MIT |

## 知识与设计参考

| 来源 | 许可 | 说明 |
| --- | --- | --- |
| **Autovisor**（https://github.com/CXRunfree/Autovisor） | MIT，Copyright (c) 2024 PengChengxu | **平台适配知识参考**：智慧树课程目录/播放器/弹窗/登录页的选择器与时序经验，以及已知缺陷清单（见 `_方案/spec/`）。本项目为独立重写，未复制其源代码；如后续引入其代码片段，将保留其 MIT 声明 |

## 明确未使用

- 未使用 March7thAssistant（GPL-3.0）的任何代码、QSS、图标或角色素材；仅参考其界面**结构与信息架构**。
- 未打包任何浏览器内核（Chromium/Chrome/Edge）。
- 未包含任何题库、考试答案或第三方课程资料。

## 许可文本获取

- GPLv3：本项目根目录 `LICENSE`；官方文本 https://www.gnu.org/licenses/gpl-3.0.txt
- LGPLv3：https://www.gnu.org/licenses/lgpl-3.0.txt
