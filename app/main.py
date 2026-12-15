"""拾光 Lumina 入口：启动 QApplication 与空的 FluentWindow。"""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication
from qfluentwidgets import FluentWindow

APP_TITLE = "拾光 Lumina"


def main() -> int:
    """创建应用与主窗口，进入 Qt 事件循环。"""
    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)

    window = FluentWindow()
    window.setWindowTitle(APP_TITLE)
    window.resize(1080, 720)
    window.show()

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
