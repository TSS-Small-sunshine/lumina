"""资料页 + 资料问答（T32）离屏 UI 单测：入库 / 列表 / 删除 / 检索 / 问答 / 错误分级。

约定：

* 全部 ``QT_QPA_PLATFORM=offscreen``，不弹真窗口、不联网；
* 资料库用**内存 sqlite**（``LibraryIndex(conn=...)``），AI 一律注入假客户端；
* 入库 / 问答都在子线程跑，用例用 ``qtbot.waitSignal`` 等页面信号（真实线程路径一起验）；
* 上传对话框用 monkeypatch 绕开（离屏没有文件选择器）。
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel

from app.pages.library_page import LibraryPage
from core.ai.client import AiAuthError, AiNetworkError, AiRateLimitError, AiResponseError
from core.library import LibraryError, LibraryIndex, MissingParserError, ParseError

#: 假客户端的固定回答（带 [1] 引用编号，用来断言引用渲染）
REPLY = "鲁菜讲究咸鲜，代表菜是葱烧海参[1]"
#: 假密钥（只在临时 ai.json 里，不联网）
API_KEY = "sk-test-1234567890abcd"


class FakeClient:
    """假的 AiClient：记调用次数，可配置成抛指定异常（验证错误分级）。"""

    def __init__(self, reply: str = REPLY, error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.chat_calls = 0
        self.closed = False

    async def chat(self, messages, *, model=None, temperature=0.0) -> str:
        """记录调用；配了 error 就直接抛（模拟 401 / 429 / 网络 / 响应格式）。"""
        self.chat_calls += 1
        if self.error is not None:
            raise self.error
        return self.reply

    async def aclose(self) -> None:
        """页面用完会关客户端（断言它真的被关掉了）。"""
        self.closed = True


class BoomIndex(LibraryIndex):
    """入库一定抛错的资料库（验证「缺解析器 / 文件坏了」的分级文案）。"""

    error: Exception = ParseError("占位错误")

    def add_document(self, path, **kwargs):  # noqa: ANN001, ANN003 - 与内核签名一致
        """直接抛预置异常，不碰磁盘。"""
        raise self.error


@pytest.fixture()
def index() -> LibraryIndex:
    """内存 sqlite 资料库（空库，用例自己灌数据）。"""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    library = LibraryIndex(conn=connection)
    try:
        yield library
    finally:
        library.close()
        connection.close()


def _write(tmp_path: Path, name: str, text: str) -> Path:
    """写一份临时资料文件。"""
    target = tmp_path / name
    target.write_text(text, encoding="utf-8")
    return target


def _ai_path(
    tmp_path: Path,
    *,
    enabled: bool = False,
    api_key: str = API_KEY,
) -> Path:
    """写一份 ai.json（明文密钥也算合法配置：内核会当手填值接受）。"""
    target = tmp_path / "ai.json"
    target.write_text(
        json.dumps(
            {
                "enabled": enabled,
                "base_url": "https://api.example.test/v1",
                "api_key": api_key,
                "chat_model": "fake-model",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return target


@pytest.fixture()
def pages(qapp: QApplication):
    """页面工厂：用例结束等后台线程收尾再销毁（避免 QThread 还在跑就被回收）。"""
    created: list[LibraryPage] = []

    def make(
        library: LibraryIndex,
        ai_path: Path | str | None = None,
        client_factory=None,
    ) -> LibraryPage:
        page = LibraryPage(
            index=library, ai_config_path=ai_path, client_factory=client_factory
        )
        created.append(page)
        return page

    yield make

    for page in created:
        for worker in (page._ingest_worker, page._ask_worker):
            if worker is not None and worker.isRunning():
                worker.wait(3000)
        page.close()
        page.deleteLater()
    qapp.processEvents()


# ---------------------------------------------------------------- 入库 / 列表 / 删除


def test_ingest_adds_documents(qapp: QApplication, qtbot, tmp_path: Path, index, pages) -> None:
    """「添加资料」→ 后台解析入库 → 列表出现一行（文件名 / 类型 / 字符数 / 时间）。"""
    page = pages(index, _ai_path(tmp_path))
    source = _write(tmp_path, "鲁菜.md", "鲁菜讲究咸鲜。代表菜有葱烧海参。")
    with qtbot.waitSignal(page.ingest_finished, timeout=5000) as blocker:
        assert page.add_paths([str(source)]) is True
    assert blocker.args == [1, 0]
    assert len(page.documents) == 1
    assert len(page.document_rows) == 1
    assert page.empty_label.isHidden()
    assert "1 份" in page.count_label.text()
    assert "已入库 1 份" in page.status_label.text()
    labels = [label.text() for label in page.document_rows[0].findChildren(QLabel)]
    assert "鲁菜" in labels
    assert "MD" in labels
    assert any("字" in text for text in labels)


def test_duplicate_ingest_updates_instead_of_duplicating(
    qapp: QApplication, qtbot, tmp_path: Path, index, pages
) -> None:
    """同一文件再入库一次是**更新**（内核按路径派生 id），列表仍只有一份。"""
    page = pages(index, _ai_path(tmp_path))
    source = _write(tmp_path, "鲁菜.md", "鲁菜讲究咸鲜。")
    for _ in range(2):
        with qtbot.waitSignal(page.ingest_finished, timeout=5000):
            page.add_paths([str(source)])
    assert len(page.documents) == 1
    assert len(page.document_rows) == 1


def test_delete_document_removes_row_and_shows_empty_state(
    qapp: QApplication, qtbot, tmp_path: Path, index, pages
) -> None:
    """行内「删除」→ remove_document + 刷新；删空了回到空状态文案。"""
    page = pages(index, _ai_path(tmp_path))
    source = _write(tmp_path, "川菜.md", "川菜讲究麻辣。")
    with qtbot.waitSignal(page.ingest_finished, timeout=5000):
        page.add_paths([str(source)])
    assert page.delete_document(page.documents[0]) is True
    assert page.documents == []
    assert page.document_rows == []
    assert not page.empty_label.isHidden()
    assert "已删除" in page.status_label.text()


def test_missing_parser_error_shows_install_hint(
    qapp: QApplication, qtbot, tmp_path: Path, pages
) -> None:
    """缺解析器 → 「需要安装解析器：uv add pypdf」（附具体包名）。"""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    boom = BoomIndex(conn=connection)
    boom.error = MissingParserError(
        "缺少可选依赖 pypdf，装好后即可解析 PDF。安装：uv add pypdf（或 pip install pypdf）"
    )
    page = pages(boom, _ai_path(tmp_path))
    source = tmp_path / "讲义.pdf"
    source.write_bytes(b"%PDF-1.4 fake")
    with qtbot.waitSignal(page.ingest_finished, timeout=5000) as blocker:
        page.add_paths([str(source)])
    assert blocker.args == [0, 1]
    assert "需要安装解析器：uv add pypdf" in page.status_label.text()
    connection.close()


def test_parse_error_says_file_unreadable(
    qapp: QApplication, qtbot, tmp_path: Path, pages
) -> None:
    """文件本身坏了 → 「文件无法解析」。"""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    boom = BoomIndex(conn=connection)
    boom.error = ParseError("正文为空，无法入库：坏文件.txt")
    page = pages(boom, _ai_path(tmp_path))
    source = _write(tmp_path, "坏文件.txt", "")
    with qtbot.waitSignal(page.ingest_finished, timeout=5000):
        page.add_paths([str(source)])
    assert "文件无法解析" in page.status_label.text()
    connection.close()


def test_library_error_says_unavailable(
    qapp: QApplication, qtbot, tmp_path: Path, pages
) -> None:
    """其它库错误（磁盘满 / 库损坏）→ 「资料库不可用」。"""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    boom = BoomIndex(conn=connection)
    boom.error = LibraryError("磁盘已满")
    page = pages(boom, _ai_path(tmp_path))
    source = _write(tmp_path, "x.md", "随便一段正文。")
    with qtbot.waitSignal(page.ingest_finished, timeout=5000):
        page.add_paths([str(source)])
    assert "资料库不可用" in page.status_label.text()
    connection.close()


def test_upload_dialog_uses_multi_select(
    qapp: QApplication, qtbot, tmp_path: Path, index, pages, monkeypatch
) -> None:
    """「添加资料」走多选对话框（测试里把它换成固定返回值）。"""
    source = _write(tmp_path, "粤菜.md", "粤菜注重原味。")
    monkeypatch.setattr(
        QFileDialog, "getOpenFileNames", lambda *args, **kwargs: ([str(source)], "")
    )
    page = pages(index, _ai_path(tmp_path))
    with qtbot.waitSignal(page.ingest_finished, timeout=5000):
        assert page.add_documents() is True
    assert len(page.documents) == 1


# ---------------------------------------------------------------- 检索


def test_search_returns_snippets_and_empty_state(
    qapp: QApplication, tmp_path: Path, index, pages
) -> None:
    """检索命中给片段；零命中给明确文案（不装作查到了）。"""
    index.add_document("鲁菜.md", text="鲁菜讲究咸鲜，代表菜有葱烧海参。")
    index.add_document("川菜.md", text="川菜讲究麻辣，代表菜有麻婆豆腐。")
    page = pages(index, _ai_path(tmp_path))
    page.refresh_documents()
    hits = page.search("鲁菜")
    assert hits
    assert page.hit_rows
    assert "命中" in page.result_hint.text()
    assert page.search("量子力学") == []
    assert page.hit_rows == []
    assert "没有找到" in page.result_hint.text()


def test_search_without_keyword_asks_for_input(
    qapp: QApplication, tmp_path: Path, index, pages
) -> None:
    """空关键词不发查询，只提示先输入。"""
    page = pages(index, _ai_path(tmp_path))
    assert page.search("  ") == []
    assert "先输入关键词" in page.result_hint.text()


# ---------------------------------------------------------------- 问答


def test_ask_online_renders_answer_and_citations(
    qapp: QApplication, qtbot, tmp_path: Path, index, pages
) -> None:
    """在线分支：回答正文含 [1] 引用编号，引用列表给出出处，客户端被正确关闭。"""
    index.add_document("鲁菜.md", text="鲁菜讲究咸鲜，代表菜有葱烧海参。")
    fake = FakeClient()
    page = pages(index, _ai_path(tmp_path, enabled=True), lambda config: fake)
    page.refresh_documents()
    with qtbot.waitSignal(page.answer_ready, timeout=5000) as blocker:
        assert page.ask("鲁菜") is True
    assert blocker.args
    assert fake.chat_calls == 1
    text = page.answer_view.toPlainText()
    assert "鲁菜" in text
    assert "[1]" in text
    assert page.citation_rows
    assert "[1]" in page.citation_rows[0].text()
    assert fake.closed is True
    qtbot.waitUntil(lambda: page.ask_button.isEnabled(), timeout=3000)


def test_ask_offline_when_ai_not_configured(
    qapp: QApplication, qtbot, tmp_path: Path, index, pages
) -> None:
    """没配 AI：按钮可用但走离线分支，明说「未配置 AI，下面是检索到的片段」。"""
    index.add_document("鲁菜.md", text="鲁菜讲究咸鲜，代表菜有葱烧海参。")
    fake = FakeClient()
    page = pages(
        index, _ai_path(tmp_path, enabled=False, api_key=""), lambda config: fake
    )
    page.refresh_documents()
    with qtbot.waitSignal(page.answer_ready, timeout=5000):
        assert page.ask("鲁菜") is True
    text = page.answer_view.toPlainText()
    assert "未配置 AI，下面是检索到的片段" in text
    assert "鲁菜" in text
    assert fake.chat_calls == 0
    assert "设置 → AI 服务" in page.ai_hint_label.text()


def test_ask_refuses_without_material(
    qapp: QApplication, qtbot, tmp_path: Path, index, pages
) -> None:
    """库里没有相关资料：不许编答案，明说「资料里没有足够依据」。"""
    page = pages(index, _ai_path(tmp_path, enabled=True))
    with qtbot.waitSignal(page.answer_ready, timeout=5000):
        page.ask("量子纠缠是什么")
    assert "资料里没有足够依据" in page.answer_view.toPlainText()


@pytest.mark.parametrize(
    ("error", "kind", "keyword"),
    [
        (AiAuthError("401 未授权"), "auth", "检查密钥"),
        (AiRateLimitError("429 太多请求"), "rate_limit", "稍后再试"),
        (AiNetworkError("连接超时"), "network", "检查网络"),
        (AiResponseError("回复为空"), "response", "换模型"),
    ],
    ids=["auth", "rate-limit", "network", "response"],
)
def test_ask_errors_are_classified(
    qapp: QApplication, qtbot, tmp_path: Path, error, kind, keyword
) -> None:
    """四类 AI 错误各给一句「下一步怎么办」（检查密钥 / 稍后再试 / 检查网络 / 换模型）。"""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    library = LibraryIndex(conn=connection)
    library.add_document("鲁菜.md", text="鲁菜讲究咸鲜。")
    page = LibraryPage(
        index=library,
        ai_config_path=_ai_path(tmp_path, enabled=True),
        client_factory=lambda config: FakeClient(error=error),
    )
    try:
        with qtbot.waitSignal(page.answer_failed, timeout=5000) as blocker:
            page.ask("鲁菜")
        assert blocker.args[0] == kind
        assert keyword in page.answer_view.toPlainText()
        qtbot.waitUntil(lambda: page.ask_button.isEnabled(), timeout=3000)
    finally:
        if page._ask_worker is not None:
            page._ask_worker.wait(3000)
        page.close()
        library.close()
        connection.close()


def test_ctrl_enter_shortcut_is_installed(
    qapp: QApplication, tmp_path: Path, index, pages
) -> None:
    """Ctrl+Enter 提交（需求点名）：快捷键挂在问题输入框上。"""
    page = pages(index, _ai_path(tmp_path))
    keys = {shortcut.key().toString() for shortcut in page.question_input.findChildren(QShortcut)}
    assert "Ctrl+Return" in keys


def test_empty_question_does_not_start_worker(
    qapp: QApplication, tmp_path: Path, index, pages
) -> None:
    """空问题不开线程，只提示。"""
    page = pages(index, _ai_path(tmp_path))
    assert page.ask("   ") is False
    assert "先输入问题" in page.answer_status.text()


# ---------------------------------------------------------------- 三档宽度


@pytest.mark.parametrize("width", [1180, 1440, 1600], ids=["1180", "1440", "1600"])
def test_no_horizontal_overflow_at_three_widths(
    qapp: QApplication, tmp_path: Path, index, pages, width: int
) -> None:
    """三档宽度下资料页（含长片段 / 长文件名）都没有横向滚动条。"""
    index.add_document(
        "中国饮食文化（超长文件名的资料示例）.md",
        text="鲁菜讲究咸鲜，代表菜有葱烧海参。" * 30,
    )
    page = pages(index, _ai_path(tmp_path, enabled=True))
    page.refresh_documents()
    page.search("鲁菜")
    page.resize(width, 900)
    page.show()
    qapp.processEvents()
    assert page.horizontalScrollBar().maximum() == 0


