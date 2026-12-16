#!/usr/bin/env python
"""打包脚本（T33）：一条命令产出可双击运行的 ``dist\\Lumina\\Lumina.exe``。

按顺序做七件事::

    1. 清理旧的 ``build/`` 与 ``dist/Lumina``（``--keep-build`` 可跳过）
    2. 用 ``packaging/lumina.spec`` 跑 PyInstaller（**onedir + 窗口程序**，无控制台）
    3. 把 ``LICENSE`` / ``THIRD-PARTY-NOTICES.md`` / ``README.md`` 拷到 exe 旁边
       （GPLv3 要求分发二进制时随附许可与第三方声明）
    4. 写 ``build-info.txt``（版本 / Python / PyInstaller / 构建时间，排查「这是哪版」）
    5. 冒烟：``Lumina.exe --smoke --shot smoke.png``，断言退出码 0、日志里有 ``SMOKE OK``、
       截图非空（窗口程序没有控制台，结论落在 ``logs/smoke.log``）
    6. **分发前清理**：删掉 ``dist/Lumina/userdata`` 与 ``dist/Lumina/logs`` 并复核没有
       cookie / 浏览器 profile 残留；**绝不要把自己的账号数据发给别人**
    7. 打印 exe 路径、exe 体积、``dist/Lumina`` 总体积、构建与启动耗时

分发提醒：打包版运行时把登录 cookie（明文 JSON）与浏览器 profile 写在 exe 同目录的
``userdata/``，日志写在 ``logs/``。第 6 步在冒烟之后（无论成功失败）都会强制清理；
清理失败或复核发现残留时脚本以非 0 退出，先别分发。

用法::

    uv run python scripts/build_app.py              # 全流程（推荐）
    uv run python scripts/build_app.py --skip-smoke # 只打包，不跑冒烟
    uv run python scripts/build_app.py --keep-build # 保留 build/（增量调试用）

为什么是 Python 脚本而不是 .ps1 / .bat：PyInstaller 必须装在本项目的解释器里，
``sys.executable`` 天然对齐 ``uv run`` 的那个；失败靠退出码而不是 ``$LASTEXITCODE``，
在 CI 里更好用。脚本可重复执行：每次先清旧产物。
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Final

#: 仓库根（本文件在 ``scripts/`` 下）。
ROOT: Final = Path(__file__).resolve().parents[1]
#: 让脚本能 ``import app.*``（读 APP_VERSION 用）：`uv run python scripts/xxx.py` 的
#: sys.path[0] 是 ``scripts/``，不补仓库根会 ModuleNotFoundError。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
#: PyInstaller 打包描述。
SPEC: Final = ROOT / "packaging" / "lumina.spec"
#: 产物根（``dist/Lumina``）。
DIST: Final = ROOT / "dist"
#: PyInstaller 中间产物。
BUILD: Final = ROOT / "build"
#: 应用名（spec 里同名，决定 ``dist/Lumina/Lumina.exe``）。
APP_NAME: Final = "Lumina"
#: 产物 exe。
EXE: Final = DIST / APP_NAME / f"{APP_NAME}.exe"
#: 窗口程序的冒烟日志（没有控制台，结论写这里）。
SMOKE_LOG: Final = DIST / APP_NAME / "logs" / "smoke.log"
#: 冒烟截图（相对 exe 目录）。
SMOKE_SHOT: Final = "smoke.png"
#: 冒烟通过标记（与 ``app.main.SMOKE_OK`` 一致，改文案要两边一起改）。
SMOKE_OK_MARK: Final = "SMOKE OK"
#: 运行期目录（默认写 exe 同目录；含明文登录 cookie / 浏览器 profile / 日志）——分发前必须不存在。
RUNTIME_DIRS: Final = ("userdata", "logs")
#: 疑似运行期数据的条目名（任意层级命中都算残留，宁可多拦不可漏发）。
_RUNTIME_LEFTOVER_NAMES: Final = frozenset({"userdata", "logs", "quiz-archive.jsonl", "library.db"})
#: 随包分发的说明文件（缺失只警告，不拦构建）。
NOTICE_FILES: Final = ("LICENSE", "THIRD-PARTY-NOTICES.md", "README.md")
#: 冒烟超时（秒）：离屏建窗口正常 2~10 秒，卡住说明打包坏了。
SMOKE_TIMEOUT_S: Final = 180
#: 打包超时（秒）：首次装 Qt 依赖会久一点。
BUILD_TIMEOUT_S: Final = 1800


def human_size(size_bytes: int) -> str:
    """字节数 → 人话（``123.4 MB``）。"""
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def dir_size(path: Path) -> int:
    """目录下所有文件的大小之和（不存在的目录算 0）。"""
    if not path.exists():
        return 0
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def clean(*, keep_build: bool) -> None:
    """删掉上一轮的产物（``dist/Lumina`` 必删，``build/`` 看参数）。

    Args:
        keep_build: 保留 ``build/`` 中间产物（PyInstaller 增量分析用）。
    """
    target = DIST / APP_NAME
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
    if not keep_build and BUILD.is_dir():
        shutil.rmtree(BUILD, ignore_errors=True)


def cleanup_runtime_data() -> list[str]:
    """删掉构建 / 冒烟后留在产物目录的 userdata/、logs/ 与 cookie 状态文件，返回被删条目名。

    打包版默认把运行期数据写在 exe 同目录：userdata/ 里有明文登录 cookie（*-storage.json）、
    浏览器 profile、配置与历史，logs/ 里有日志。**绝不把自己的账号数据发给别人。**
    删除失败直接抛 OSError，由 main 转成失败退出（不静默放过）。
    """
    root = EXE.parent
    removed: list[str] = []
    if not root.is_dir():
        return removed
    targets: list[Path] = [root / name for name in RUNTIME_DIRS if (root / name).exists()]
    for entry in root.iterdir():
        if entry.name.startswith("browser-profile") or entry.name.endswith("-storage.json"):
            if entry not in targets:
                targets.append(entry)
    for target in targets:
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        removed.append(target.name)
    return removed


def runtime_leftovers() -> list[str]:
    """列出 dist/Lumina 里疑似运行期数据的残留（相对路径，POSIX 风格）。"""
    root = EXE.parent
    if not root.is_dir():
        return []
    leftovers: list[str] = []
    for entry in root.rglob("*"):
        name = entry.name
        if (
            name in _RUNTIME_LEFTOVER_NAMES
            or name.startswith("browser-profile")
            or name.endswith("-storage.json")
        ):
            leftovers.append(entry.relative_to(root).as_posix())
    return sorted(leftovers)


def guard_dist() -> bool:
    """清理运行期数据并复核分发目录；返回 True 表示可以分发（同时打印醒目提示）。"""
    print("    清理运行期数据（userdata/、logs/、浏览器 profile / cookie 状态文件）……")
    try:
        removed = cleanup_runtime_data()
    except OSError as err:
        print(f"    ！！清理失败：{err}")
        print("    ！！分发目录可能含登录 cookie / 个人数据，先别分发。")
        return False
    print(f"    已清理：{'、'.join(removed) if removed else '（无残留，无需清理）'}")
    leftovers = runtime_leftovers()
    if leftovers:
        print("    ！！仍发现疑似运行期数据残留：" + "、".join(leftovers[:10]))
        print("    ！！先别分发：请手动删除后再确认 dist/Lumina 下没有 userdata/ 与 logs/。")
        return False
    print("！" * 36)
    print("！！分发前确认：dist/Lumina 下没有 userdata/、logs/（构建脚本已自动清理）。")
    print("！！userdata/ 含明文登录 cookie 与浏览器 profile —— 绝不要把自己的账号数据发给别人。")
    print("！" * 36)
    return True


def require_pyinstaller() -> bool:
    """检查 PyInstaller 是否装在本解释器里；没装给出安装提示并返回 ``False``。"""
    if importlib.util.find_spec("PyInstaller") is not None:
        return True
    print("缺少 PyInstaller。先安装（dev 依赖，走清华镜像）：")
    print("    uv add --dev pyinstaller")
    return False


def build() -> float:
    """跑 PyInstaller，返回耗时（秒）；失败抛 ``RuntimeError``。"""
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        str(SPEC),
        "--noconfirm",
        "--clean",
        "--log-level=WARN",
        "--distpath",
        str(DIST),
        "--workpath",
        str(BUILD),
    ]
    print("    " + " ".join(cmd))
    started = time.perf_counter()
    result = subprocess.run(cmd, cwd=str(ROOT), timeout=BUILD_TIMEOUT_S)
    elapsed = time.perf_counter() - started
    if result.returncode != 0:
        raise RuntimeError(f"PyInstaller 打包失败（退出码 {result.returncode}）")
    if not EXE.is_file():
        raise RuntimeError(f"打包结束但没找到 exe：{EXE}")
    return elapsed


def copy_notices() -> list[str]:
    """把许可与第三方声明拷到 exe 旁边，返回实际拷过去的文件名。"""
    copied: list[str] = []
    target_dir = EXE.parent
    for name in NOTICE_FILES:
        source = ROOT / name
        if not source.is_file():
            print(f"    警告：缺少 {name}，未随包分发（许可要求见 THIRD-PARTY-NOTICES.md）")
            continue
        shutil.copy2(source, target_dir / name)
        copied.append(name)
    return copied


def write_build_info(copied: Sequence[str]) -> Path:
    """写 ``build-info.txt``：出问题时用户把这一段贴过来就够了。"""
    from app.diagnostics import APP_VERSION  # 纯数据模块，不 import Qt

    try:
        import PyInstaller

        pyinstaller_version = PyInstaller.__version__
    except ImportError:  # pragma: no cover - 前面已检查过
        pyinstaller_version = "unknown"
    notice_text = "、".join(copied) if copied else "（无）"
    lines = [
        "拾光 Lumina 构建信息",
        f"构建时间：{datetime.now().astimezone():%Y-%m-%d %H:%M:%S}",
        f"应用版本：{APP_VERSION}",
        f"Python：{sys.version.split()[0]}",
        f"PyInstaller：{pyinstaller_version}",
        "包形态：onedir / 窗口程序（无控制台）",
        "用户数据：exe 同目录 userdata/（不可写时回落 %LOCALAPPDATA%\\Lumina\\userdata）",
        f"随包说明文件：{notice_text}",
        "分发提示：userdata/、logs/ 含明文登录 cookie 与个人数据；绝不要外发（构建脚本已自动清理）",
    ]
    target = EXE.parent / "build-info.txt"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def check_assets() -> list[str]:
    """检查关键资源真的进了包；返回缺失项（空列表=全在）。

    QSS 模板、Qt 平台插件、Playwright 驱动缺一个，双击后就是「能开但一片空白」或
    「点开始起不来浏览器」，冒烟截图看不出来浏览器那条，所以这里按文件核对。
    """
    internal = EXE.parent / "_internal"
    required = {
        "QSS 模板": internal / "resources" / "qss" / "dark" / "controls.qss",
        "Qt 平台插件": internal / "PySide6" / "plugins" / "platforms" / "qwindows.dll",
        "Qt 核心库": internal / "PySide6" / "Qt6Core.dll",
        "Playwright 驱动": internal / "playwright" / "driver" / "node.exe",
    }
    return [f"{label}（{path}）" for label, path in required.items() if not path.is_file()]


def verify_smoke() -> tuple[bool, float]:
    """跑 exe 冒烟，返回 ``(是否通过, 耗时秒)``。

    断言三件事：退出码 0、输出（含窗口程序的 ``logs/smoke.log``）里有 ``SMOKE OK``、
    截图存在且非空。
    """
    shot = EXE.parent / SMOKE_SHOT
    shot.unlink(missing_ok=True)
    SMOKE_LOG.unlink(missing_ok=True)
    started = time.perf_counter()
    result = subprocess.run(
        [str(EXE), "--smoke", "--shot", SMOKE_SHOT],
        cwd=str(EXE.parent),
        timeout=SMOKE_TIMEOUT_S,
        capture_output=True,
        text=True,
    )
    elapsed = time.perf_counter() - started
    output = (result.stdout or "") + (result.stderr or "")
    if SMOKE_LOG.is_file():
        output += SMOKE_LOG.read_text(encoding="utf-8", errors="replace")
    problems: list[str] = []
    if result.returncode != 0:
        problems.append(f"退出码 {result.returncode}（应为 0）")
    if SMOKE_OK_MARK not in output:
        problems.append(f"输出里没有 {SMOKE_OK_MARK!r}")
    if not shot.is_file() or shot.stat().st_size <= 0:
        problems.append(f"截图缺失或为空：{shot}")
    if problems:
        print("    冒烟失败：" + "；".join(problems))
        tail = "\n".join(output.strip().splitlines()[-12:])
        if tail:
            print("    ---- 输出尾部 ----")
            print(tail)
        return False, elapsed
    print(f"    冒烟通过：SMOKE OK，截图 {human_size(shot.stat().st_size)}（{shot.name}）")
    return True, elapsed


def main(argv: Sequence[str] | None = None) -> int:
    """入口：返回进程退出码（0 成功 / 1 失败）。"""
    parser = argparse.ArgumentParser(description="打包拾光 Lumina（PyInstaller onedir）")
    parser.add_argument("--skip-smoke", action="store_true", help="只打包，不跑离屏冒烟")
    parser.add_argument("--keep-build", action="store_true", help="保留 build/ 中间产物")
    args = parser.parse_args(list(sys.argv[1:]) if argv is None else list(argv))

    if not require_pyinstaller():
        return 1

    print(f"[1/7] 清理旧产物（dist/{APP_NAME}、build/）")
    clean(keep_build=args.keep_build)

    print("[2/7] PyInstaller 打包（onedir、窗口程序、无控制台）")
    try:
        build_s = build()
    except (RuntimeError, subprocess.TimeoutExpired) as err:
        print(f"    打包失败：{err}")
        return 1
    print(f"    完成，耗时 {build_s:.1f}s")

    print("[3/7] 拷贝许可与说明文件")
    copied = copy_notices()
    print(f"    {'、'.join(copied) if copied else '（没有可拷的文件）'}")

    print("[4/7] 写 build-info.txt")
    info = write_build_info(copied)
    print(f"    {info}")

    exit_code = 0
    smoke_s = 0.0
    try:
        missing = check_assets()
        if missing:
            print("    资源缺失：" + "；".join(missing))
            print("    打包产物不完整，先别分发。")
            exit_code = 1
        elif args.skip_smoke:
            print("[5/7] 跳过冒烟（--skip-smoke）")
        else:
            print("[5/7] 冒烟验证（离屏；窗口程序结论看 logs/smoke.log）")
            ok, smoke_s = verify_smoke()
            if not ok:
                exit_code = 1
    finally:
        # 无论冒烟成功、失败还是被跳过，离开前都把产物里的真实账号数据清干净。
        print("[6/7] 分发前清理与复核（userdata/、logs/ 绝不进分发包）")
        if not guard_dist():
            exit_code = 1

    if exit_code != 0:
        return exit_code

    print("[7/7] 汇总")
    exe_size = EXE.stat().st_size
    total = dir_size(EXE.parent)
    print(f"    exe：{EXE}")
    print(f"    exe 体积：{human_size(exe_size)}")
    print(f"    dist/{APP_NAME} 总体积：{human_size(total)}")
    print(f"    构建耗时：{build_s:.1f}s；冒烟启动耗时：{smoke_s:.1f}s")
    print("完成：双击 dist/Lumina/Lumina.exe 即可运行；分发时只发 dist/Lumina 目录本身，")
    print("      并确认其中没有 userdata/、logs/ —— 绝不要把自己的账号数据发给别人。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
