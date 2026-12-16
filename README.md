# 拾光 Lumina

智慧树网课的自动化学习助手：把课程稳定跑完，并把内容沉淀成可复习的资料。

> 仅供个人学习研究使用，请于 24 小时内自行删除相关数据（见文末免责声明）。

## 技术栈

| 层次 | 选型 |
| --- | --- |
| 语言 / 运行时 | CPython 3.12（`>=3.12,<3.13`） |
| 依赖管理 | uv（清华 PyPI 镜像，`uv.lock` 锁定） |
| 界面 | PySide6 6.11.2 + PySide6-Fluent-Widgets 1.11.3（GPLv3） |
| 窗口 | PySideSix-Frameless-Window 0.8.1（Mica / 自绘标题栏） |
| 自动化 | Playwright ≥1.49（`channel=msedge/chrome`，不打包浏览器内核） |
| 配置 / 网络 | pydantic v2、httpx |
| 图像 / 重试 | Pillow、tenacity |
| 质量 | pytest + pytest-asyncio + pytest-qt + ruff |

## 目录结构

```
lumina/
├─ app/                 界面层（Qt，只在主线程）
│  ├─ main.py           入口：QApplication + FluentWindow
│  ├─ main_window.py    FluentWindow 派生、导航装配、托盘
│  ├─ pages/            运行 / 课程 / 资料 / 设置 / 关于
│  ├─ components/       状态卡、进度环、日志面板等可复用控件
│  ├─ theme/            design tokens、QSS 加载、字体
│  └─ bus.py            EventBus（Qt Signal）
├─ core/                内核层（工作线程）
│  ├─ runner.py         任务编排（开始 / 暂停 / 停止 / 跳过）
│  ├─ session.py        浏览器与持久化 profile
│  ├─ auth.py           登录与登录态探针
│  ├─ events.py         Event dataclass（唯一跨线程契约）
│  ├─ platform/         平台适配器注册表
│  │  └─ adapters/      legacy / wisdom / fusion / hike / ai_smart
│  ├─ playback/         播放状态机、进度对齐、干扰处理
│  └─ diagnose/         诊断包、DOM 快照与 fixture 录制
├─ spec/                选择器 / 时序 / 状态机等知识抽取
├─ tests/               单测与 fixture
├─ resources/           icons、qss/{light,dark}
├─ tools/               开发期探测 / 学习脚本（命令行）
├─ scripts/             打包脚本（build_app.py：一条命令出 exe）
├─ packaging/           PyInstaller 描述（lumina.spec）
├─ docs/                使用文档（如 docs/打包.md）
├─ pyproject.toml       依赖与工程配置
├─ uv.lock              锁定的依赖版本
└─ README.md / LICENSE
```

> 当前状态（2026-12-15）：骨架已就位——主题 token + 两套 QSS、事件契约、适配器注册表与 5 个空适配器、播放状态机、runner 骨架；**121 项测试全绿**。真实 Playwright 内核与页面尚未实现（下一步）。

## 环境准备

需要 Windows 10 21H2+ / 11 x64、CPython 3.12、[uv](https://docs.astral.sh/uv/)。

```powershell
# 依赖安装（默认走清华镜像，见 pyproject.toml 的 [[tool.uv.index]]）
uv sync

# 若在别处 pip 安装，同样建议设置镜像
$env:PIP_INDEX_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"
```

## 如何运行

```powershell
uv run python -m app.main
```

无显示环境下自检（CI / 无头验证）：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
uv run python -c "from PySide6.QtWidgets import QApplication; from qfluentwidgets import FluentWindow; import sys; app=QApplication(sys.argv); w=FluentWindow(); print('window-ok')"
```

## 打包（Windows 可执行文件）

一条命令：构建 onedir 窗口程序 + 顺带跑一次离屏冒烟。

```powershell
uv sync                                  # 首次：装运行时依赖与 pyinstaller（dev 组）
uv run python scripts/build_app.py
```

产物是 `dist\Lumina\Lumina.exe`，分发时只发 `dist\Lumina` 目录本身（onedir，exe 离不开 `_internal`）。**分发前确认 `dist\Lumina` 下没有 `userdata/`、`logs/`（构建脚本已自动清理）；绝不要把自己的账号数据发给别人。** 脚本还会把 `LICENSE` / `THIRD-PARTY-NOTICES.md` 拷到 exe 旁边、核对 QSS 与 Qt 插件与 Playwright 驱动是否进包、跑 `Lumina.exe --smoke --shot smoke.png`（离屏；窗口程序没有控制台时结论落在 `logs\smoke.log`，命令行里跑则直接打在终端），并在冒烟结束后**自动删除并复核** `dist\Lumina\userdata` 与 `dist\Lumina\logs`（`logs\smoke.log` 随之清掉，属正常现象）。

- 环境要求 / 体积 / 常见失败排查：[docs/打包.md](docs/打包.md)
- 许可与再分发：[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)（GPLv3 要求分发二进制时随附 `LICENSE`、第三方声明与对应源码 + 构建方式）
- 包内**不含浏览器内核**：自动化只用系统 Edge（`channel=msedge`）；首次运行在 exe 同目录生成 `userdata\`（目录不可写时回落 `%LOCALAPPDATA%\Lumina\userdata`）。**`userdata/` 里的登录态是明文 cookie 与浏览器 profile（不是 DPAPI / 密码加密），`userdata/`、`logs/` 还可能有课程名、题目等个人信息：不要随包分发，也不要上传网盘或发给别人。**

## 安全与隐私（请先读）

- **登录态是明文 cookie**：`userdata/browser-profile-storage.json` 与 `userdata/browser-profile/` 保存可复用登录态的浏览器 profile，**没有 DPAPI / 密码加密**；拿到目录的人可以直接复用账号会话。请勿外发 `userdata/`。
- **API Key 只是本机可逆混淆**：`userdata/ai.json` 里的 api_key 用 base64 + 用户名盐混淆，**不是加密**，任何拿到文件的人都能还原；请勿外发 `ai.json`。
- **诊断包已脱敏但仍有个人信息**：配置按键名脱敏，字符串值、`logs/*.jsonl`、`quiz-archive.jsonl` 中的 Bearer / api_key / token / password / URL 凭据 / query 参数会逐行 scrub；但包内仍可能包含课程名、题目与答案等学习信息，只在信任的范围内发送。
- **分发包**：构建脚本在冒烟后自动清理 `dist/Lumina/userdata` 与 `dist/Lumina/logs` 并复核；**分发前确认 `dist\Lumina` 下没有 `userdata/`、`logs/`（构建脚本已自动清理）；绝不要把自己的账号数据发给别人。**

## 许可

本项目整体以 **GNU General Public License v3.0**（GPL-3.0-or-later）发布。
原因是界面组件库 PySide6-Fluent-Widgets 采用 GPLv3。

- 许可全文：见 [`LICENSE`](LICENSE)；若该文件缺失或有 `LICENSE-TODO.md`，请以其说明为准补齐。
- 第三方组件与许可（PySide6 / Frameless 的 LGPLv3 可替换声明、Playwright、Pillow、httpx 等，以及 Autovisor 知识来源）：见 [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)。
- 分发二进制时必须同时提供对应源码与构建方式（`pyproject.toml` + `uv.lock`）。

## 免责声明

1. 本项目仅供**个人学习研究**与自动化技术实践，不得用于任何商业用途或违反平台服务条款的场景。
2. 使用本项目可能违反课程平台的使用协议，导致**账号被限制、课程成绩异常**等后果，**风险自负**，作者不承担任何责任。
3. 请勿将本项目用于代替本人学习、考试作弊或任何学术不端行为。
4. 请在体验或测试完成后 **24 小时内**删除本项目及其产生的所有数据（`userdata/`、`logs/` 等）。
5. 本项目不提供任何预编译成品分发，亦不附带任何题库或考试答案。
