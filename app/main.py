"""拾光 Lumina 入口：启动 QApplication 与主窗口。"""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from app.main_window import APP_TITLE, MainWindow


def main() -> int:
    """创建应用与主窗口，进入 Qt 事件循环。"""
    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)

    window = MainWindow()
    window.show()

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
