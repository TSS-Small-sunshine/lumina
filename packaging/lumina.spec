# -*- mode: python ; coding: utf-8 -*-
"""拾光 Lumina 的 PyInstaller 打包描述（T33）。

用法（不要直接 pyinstaller 这个文件，走脚本，脚本会清理旧产物并跑冒烟）::

    uv run python scripts/build_app.py

产物::

    dist\\Lumina\\Lumina.exe          # 双击即用的窗口程序（onedir，无控制台）
    dist\\Lumina\\_internal\\          # Python 运行时 + PySide6 + qfluentwidgets + resources
    dist\\Lumina\\THIRD-PARTY-NOTICES.md / LICENSE / README.md   # 由脚本拷进来

为什么是 onedir 而不是 onefile：PySide6 是 LGPL-3.0，必须有「可替换 Qt 库」的形态
（详见 ``THIRD-PARTY-NOTICES.md``）；onefile 每次启动都要解压几百 MB 到临时目录，
启动慢且有杀软误报风险，也不满足可替换要求。

不做的事：

* **不打包浏览器内核**：自动化只用系统 Edge（``channel=msedge``）；Playwright 的驱动
  （``driver/node.exe``）要跟着走，但不带 Chromium/Chrome/Edge。
* **不打图标**：仓库 ``resources/icons`` 目前只有 ``.gitkeep``；放了 ``*.ico`` 后这里的
  ``ICON`` 会自动取第一个，不用改脚本。
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

#: 仓库根（SPECPATH 是本文件所在的 ``packaging/`` 目录，往上跳一级就是仓库根）。
ROOT = Path(SPECPATH).resolve().parent
#: 产物名（决定 ``dist\Lumina\Lumina.exe``）。
APP_NAME = "Lumina"

# ---- 图标：resources/icons 下有 .ico 就用，没有就留空（窗口用 Qt 默认图标）----
_ICONS = sorted((ROOT / "resources" / "icons").glob("*.ico"))
ICON = str(_ICONS[0]) if _ICONS else None

# ---- 数据文件：全都落到 _internal 下（app.paths.resource_dir() 就是 _MEIPASS）----
datas = [
    # QSS 模板与图标：app/theme/qss.py 按 resource_dir()/resources 找
    (str(ROOT / "resources"), "resources"),
]
# qfluentwidgets 的图标资源编译在 _rc/resource.py 里，没有独立数据文件；
# 仍按需求 collect 一次：升级到改用数据文件的版本时不用再改这里。
datas += collect_data_files("qfluentwidgets")
# Playwright 驱动（node.exe + driver/package）：没它跑课程时起不来浏览器；
# 但**只有驱动**，浏览器本体仍用系统的 Edge。
datas += collect_data_files("playwright", includes=["driver/**"])

hiddenimports = [
    # qfluentwidgets 的 __init__ 用 * 导入，子模块多为间接引用，全量收集最稳
    *collect_submodules("qfluentwidgets"),
    "qframelesswindow",
    # 内核里的惰性导入（点「开始」才 import，静态分析看不到）
    "app.runner_worker",
]

excludes = [
    # 与本程序无关的重家伙（能显著压体积）
    "tkinter",
    "_tkinter",
    "turtle",
    "matplotlib",
    "numpy",
    "pandas",
    "scipy",
    "IPython",
    "jupyter",
    # 只在开发期用
    "pytest",
    "_pytest",
    "pytestqt",
    "pytest_asyncio",
    "pluggy",
    "PyInstaller",
    "pyinstaller",
    # 只用 async_api，sync_api 不必带
    "playwright.sync_api",
    # Qt 里没用到的模块（20 多个，别让它们把体积撑起来）
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuick3D",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DExtras",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtSpatialAudio",
    "PySide6.QtBluetooth",
    "PySide6.QtNfc",
    "PySide6.QtPositioning",
    "PySide6.QtLocation",
    "PySide6.QtSerialPort",
    "PySide6.QtSerialBus",
    "PySide6.QtSensors",
    "PySide6.QtWebSockets",
    "PySide6.QtWebChannel",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtStateMachine",
    "PySide6.QtTest",
    "PySide6.QtHelp",
    "PySide6.QtDesigner",
    "PySide6.QtUiTools",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtGraphs",
    "PySide6.QtNetworkAuth",
    "PySide6.QtTextToSpeech",
    # 无边框窗口的「网页窗口」变体（默认不用，别把 QtWebEngine 拖进来）
    "qframelesswindow.webengine",
]

a = Analysis(
    [str(ROOT / "app" / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # 窗口程序：双击不弹黑框（自检结论走 logs/smoke.log）
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)
