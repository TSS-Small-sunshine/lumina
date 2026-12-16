"""资料页（T32：从布局壳变成真实功能页）。

三块自上而下，同一页里完成「入库 → 检索 → 问答」，不新增导航：

* **资料列表**：顶部「添加资料」多选文件 → :class:`app.workers.IngestWorker` 在后台线程
  逐份解析入库（**不阻塞 UI**，期间显示「正在解析 2/5：xxx.pdf」）→ 完成后刷新列表；
  每行显示文件名 / 类型 / 字符数 / 入库时间，行内「删除」或右键菜单删除一份资料；
* **检索**：输入关键词 → :meth:`core.library.LibraryIndex.search` → 片段列表；
  零命中时给明确文案（不装作查到了）；
* **问答**：输入问题（Ctrl+Enter 也能提交）→ :func:`core.ai.answer` 在后台线程跑
  （asyncio 在子线程，UI 不卡）→ 回答正文 + 引用列表；``refused`` 显示「资料里没有足够依据」，
  ``offline``（没配 AI）显示「未配置 AI，下面是检索到的片段」，并常驻一行「到设置 → AI 服务…」。

错误分级（需求原文）：

=================== ========================================================
情况                 界面文案
=================== ========================================================
MissingParserError  「需要安装解析器：uv add pypdf」（附具体包名）
ParseError          「文件无法解析：…」
其它库错误           「资料库不可用：…」
AiAuthError         「检查密钥：…」
AiRateLimitError    「稍后再试：…」
AiNetworkError      「检查网络：…」
AiResponseError     「换模型：…」
=================== ========================================================

依赖注入：``index`` / ``index_factory`` / ``ai_config_path`` / ``client_factory`` 四个参数
全部可选——测试传内存 sqlite 与假 AI 客户端，真机走 ``userdata/library.db`` 与
``userdata/ai.json``；页面自己也绝不联网（是否联网只由 AI 配置决定）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon, LineEdit

from app.components.breakpoints import BP_COMPACT, ResponsivePage
from app.pages.base import (
    Page,
    make_card,
    make_divider,
    make_label,
    make_push_button,
    mono_font,
)
from app.workers import (
    AI_ERROR_AUTH,
    AI_ERROR_NETWORK,
    AI_ERROR_RATE_LIMIT,
    AI_ERROR_RESPONSE,
    AsyncWorker,
    IngestFailure,
    IngestWorker,
)
from core.ai import AiConfig, RagAnswer, answer, load_ai_config
from core.ai.rag import OFFLINE_NOTICE
from core.library import (
    DEFAULT_SEARCH_LIMIT,
    Document,
    LibraryError,
    LibraryIndex,
    SearchHit,
)

__all__ = [
    "ASK_ERROR_LABELS",
    "EMPTY_LIBRARY_HINT",
    "NO_AI_HINT",
    "OFFLINE_ANSWER_HEAD",
    "REFUSED_ANSWER_HEAD",
    "UPLOAD_FILTER",
    "LibraryPage",
]

LOGGER = logging.getLogger(__name__)

#: 文件选择框的过滤器（只列内核支持的六种格式，选到别的格式也没意义）
UPLOAD_FILTER: Final = "资料文件 (*.txt *.md *.html *.htm *.pdf *.docx *.pptx)"
#: 空资料库提示（不编数据，也不留一块空白）
EMPTY_LIBRARY_HINT: Final = (
    "还没有资料：点右上角「添加资料」选文件（支持 txt / md / html / pdf / docx / pptx）。"
)
#: 没配 AI 时常驻的提示（需求原文：按钮可用，走离线分支）
NO_AI_HINT: Final = "未配置 AI：提问会走离线检索；到「设置 → AI 服务」配置密钥可启用问答。"
#: 离线分支的抬头（需求原文）
OFFLINE_ANSWER_HEAD: Final = "未配置 AI，下面是检索到的片段"
#: 拒答的抬头（资料里没有依据时不许编）
REFUSED_ANSWER_HEAD: Final = "资料里没有足够依据"

#: 问答错误分类 → 人话抬头（正文由 :func:`app.workers.classify_ai_error` 给出）
ASK_ERROR_LABELS: Final[dict[str, str]] = {
    AI_ERROR_AUTH: "密钥问题",
    AI_ERROR_RATE_LIMIT: "请求被限流",
    AI_ERROR_NETWORK: "网络不通",
    AI_ERROR_RESPONSE: "模型响应异常",
}

#: 资料表格列：(表头, 固定宽度, 是否吃剩余宽度)。0 宽 = 拉伸列。
DOC_COLUMNS: Final[tuple[tuple[str, int, bool], ...]] = (
    ("文件名", 0, True),
    ("类型", 56, False),
    ("字符数", 76, False),
    ("入库时间", 104, False),
    ("操作", 64, False),
)

#: 入库 / 检索都要的一个「本地库」提示（不联网这件事用户看得见才放心）
LIBRARY_NOTE: Final = "资料只在本地解析与索引（sqlite/FTS5）；AI 默认关闭，启用后才调用你配置的接口。"


def _clip(text: str, limit: int) -> str:
    """超长文本截断加省略号（表格一行放不下时唯一的处理方式）。"""
    value = (text or "").strip().replace("\n", " ")
    if limit <= 0 or len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _stamp(document: Document) -> str:
    """入库时间（UTC 落库）→ 本地 ``MM-DD HH:MM``。"""
    try:
        return document.added_at.astimezone().strftime("%m-%d %H:%M")
    except (OSError, ValueError):
        return "—"


def _chars_text(count: int) -> str:
    """字符数显示：1 万以上折成 ``1.2 万字``（表格列宽有限）。"""
    if count >= 10_000:
        return f"{count / 10_000:.1f} 万字"
    return f"{count} 字"


class LibraryPage(ResponsivePage, Page):
    """资料页：入库 / 列表 / 检索 / 问答（全部走注入的内核，页面不自己解析文件）。"""

    page_id = "LibraryPage"
    page_title = "资料"
    page_subtitle = "课程资料、解析状态与带引用的问答"

    #: 一批文件入库完成（成功数, 失败数）：测试与主窗口都可以等它
    ingest_finished = Signal(int, int)
    #: 回答就绪（载荷是 :class:`core.ai.RagAnswer`）
    answer_ready = Signal(object)
    #: 回答失败（错误分类, 人话消息）
    answer_failed = Signal(str, str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        index: LibraryIndex | None = None,
        index_factory: Callable[[], LibraryIndex] | None = None,
        ai_config_path: Path | str | None = None,
        client_factory: Callable[[AiConfig], Any] | None = None,
    ) -> None:
        """四个依赖都可注入（见模块 docstring）；默认值是「真机路径 + 真客户端」。

        Args:
            parent: 父控件。
            index: 现成的资料库（测试传内存 sqlite；给了就不再建）。
            index_factory: 懒创建资料库的工厂（真机由主窗口按配置目录推出库文件）。
            ai_config_path: ``ai.json`` 路径（``None`` = ``userdata/ai.json``）。
            client_factory: AI 客户端工厂（测试注入假客户端，**不联网**）。
        """
        #: 注入的资料库（None = 第一次用到时按工厂建）
        self._index = index
        self._index_factory = index_factory
        #: AI 配置路径（每次提问都重新读，设置页改完立刻生效，不用重启）
        self._ai_config_path = ai_config_path
        #: AI 客户端工厂（None = 让 core.ai 自建，真机就是联网那条路）
        self._client_factory = client_factory
        #: 当前列表（删除 / 刷新后整体重建）
        self.documents: list[Document] = []
        #: 资料行控件（测试断言行数用）
        self.document_rows: list[QWidget] = []
        #: 最近一次检索结果
        self.hits: list[SearchHit] = []
        #: 检索结果行控件
        self.hit_rows: list[QWidget] = []
        #: 引用行控件（回答下方）
        self.citation_rows: list[QWidget] = []
        #: 后台线程（同一时刻只允许一个入库 / 一个问答）
        self._ingest_worker: IngestWorker | None = None
        self._ask_worker: AsyncWorker | None = None
        #: 本批入库的失败明细（收尾时汇总成一行文案）
        self._ingest_failures: list[IngestFailure] = []
        super().__init__(parent)

        self.header_actions.addWidget(
            make_push_button("添加资料", "PrimaryButton", FluentIcon.FOLDER_ADD),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )
        self.upload_button = self.header_actions.itemAt(0).widget()
        self.upload_button.clicked.connect(lambda: self.add_documents())

        self.body.addWidget(self._build_materials_card())
        self.body.addWidget(self._build_search_card())
        self.body.addWidget(self._build_qa_card())
        self.body.addWidget(make_label(LIBRARY_NOTE, "Muted", wrap=True))
        self.body.addStretch(1)

        self.refresh_documents()
        self.reload_ai_config()
        self.install_breakpoints()

    # ---------- 资料库入口 ----------

    def _ensure_index(self) -> LibraryIndex:
        """懒创建资料库（第一次用到才开库：静态预览不会平白生成一个 .db）。"""
        if self._index is None:
            factory = self._index_factory
            self._index = factory() if factory is not None else LibraryIndex()
        return self._index

    @property
    def index(self) -> LibraryIndex | None:
        """当前资料库（还没建时为 ``None``；测试 / 诊断用）。"""
        return self._index

    # ---------- 资料列表 ----------

    def _build_materials_card(self) -> QFrame:
        """资料列表卡：计数 + 表头 + 行 + 状态行。"""
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(make_label("资料列表", "CardTitle"), 1)
        self.count_label = make_label("0 份 · 0 字", "Muted")
        self.count_label.setFont(mono_font(11))
        head.addWidget(
            self.count_label, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        layout.addLayout(head)
        layout.addWidget(
            make_label(
                "解析在本机完成：PDF 需要 pypdf、Word 需要 python-docx、PPT 需要 python-pptx",
                "CardSubtitle",
                wrap=True,
            )
        )
        layout.addWidget(make_divider())
        layout.addWidget(self._doc_header_row())
        layout.addWidget(make_divider())

        self.doc_rows_box = QVBoxLayout()
        self.doc_rows_box.setContentsMargins(0, 2, 0, 2)
        self.doc_rows_box.setSpacing(6)
        layout.addLayout(self.doc_rows_box)
        self.empty_label = make_label(EMPTY_LIBRARY_HINT, "Muted", wrap=True)
        layout.addWidget(self.empty_label)

        layout.addWidget(make_divider())
        self.status_label = make_label("资料库就绪", "Muted", wrap=True)
        layout.addWidget(self.status_label)
        self.materials_card = card
        return card

    @staticmethod
    def _doc_header_row() -> QWidget:
        """资料表头（列宽与数据行一致）。"""
        header = QWidget()
        layout = QHBoxLayout(header)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(12)
        for title, width, stretch in DOC_COLUMNS:
            label = make_label(title, "TableHeader")
            if stretch:
                layout.addWidget(label, 1)
            else:
                label.setFixedWidth(width)
                layout.addWidget(label, 0)
        return header

    def _doc_row(self, document: Document) -> QWidget:
        """一份资料 → 一行（文件名 / 类型 / 字符数 / 入库时间 / 删除）。"""
        row = QWidget()
        row.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        row.customContextMenuRequested.connect(
            lambda pos, doc=document, host=row: self._show_row_menu(doc, host, pos)
        )
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        title = make_label(_clip(document.title, 40), "CardTitle")
        title.setToolTip(document.path)
        values = (
            title,
            make_label(document.kind.value.upper(), "Muted"),
            make_label(_chars_text(document.char_count), "Muted"),
            make_label(_stamp(document), "Muted"),
        )
        values[2].setFont(mono_font(11))
        values[3].setFont(mono_font(11))
        for (_title, width, stretch), widget in zip(DOC_COLUMNS[:4], values, strict=True):
            if stretch:
                layout.addWidget(widget, 1)
            else:
                widget.setFixedWidth(width)
                layout.addWidget(widget, 0)

        delete_button = make_push_button("删除", "SecondaryButton")
        delete_button.setToolTip(f"从资料库移除《{document.title}》（不删原文件）")
        delete_button.setFixedWidth(56)
        delete_button.clicked.connect(lambda: self.delete_document(document))
        layout.addWidget(delete_button, 0)
        return row

    def _show_row_menu(self, document: Document, host: QWidget, pos: object) -> None:
        """右键菜单：删除这份资料（与行内「删除」按钮同一个入口）。"""
        menu = QMenu(host)
        menu.addAction("删除这份资料").triggered.connect(
            lambda: self.delete_document(document)
        )
        menu.exec(host.mapToGlobal(pos))

    def _clear_document_rows(self) -> None:
        """清空资料行（重建列表前先拆）。"""
        for row in self.document_rows:
            self.doc_rows_box.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.document_rows.clear()

    def refresh_documents(self) -> list[Document]:
        """重读资料列表并重建表格（入库完成 / 删除后都走这里）。"""
        try:
            documents = self._ensure_index().list_documents()
        except LibraryError as err:
            self.documents = []
            self._clear_document_rows()
            self.empty_label.setVisible(True)
            self.count_label.setText("0 份 · 0 字")
            self.status_label.setText(f"资料库不可用：{err}")
            return []
        self.documents = list(documents)
        self._clear_document_rows()
        for document in self.documents:
            row = self._doc_row(document)
            self.doc_rows_box.addWidget(row)
            self.document_rows.append(row)
        self.empty_label.setVisible(not self.documents)
        total_chars = sum(document.char_count for document in self.documents)
        self.count_label.setText(f"{len(self.documents)} 份 · {_chars_text(total_chars)}")
        self.status_label.setText(
            f"资料库就绪：{len(self.documents)} 份资料" if self.documents else EMPTY_LIBRARY_HINT
        )
        return self.documents

    def delete_document(self, document: Document | str) -> bool:
        """删除一份资料（连带切块与索引），然后刷新列表。

        Args:
            document: :class:`core.library.Document` 或文档 id。

        Returns:
            ``True`` 表示确实删掉了一份。
        """
        doc_id = document.id if isinstance(document, Document) else str(document)
        try:
            removed = self._ensure_index().remove_document(doc_id)
        except LibraryError as err:
            self.status_label.setText(f"资料库不可用：{err}")
            return False
        self.refresh_documents()
        if removed:
            self.status_label.setText(f"已删除：{_clip(str(doc_id), 32)}（原文件保留在磁盘上）")
        return removed

    # ---------- 添加入库（后台线程） ----------

    def add_documents(self) -> bool:
        """弹多选文件对话框 → 后台入库；用户取消返回 ``False``。"""
        files, _ = QFileDialog.getOpenFileNames(
            self, "添加资料", str(Path.home()), UPLOAD_FILTER
        )
        if not files:
            return False
        return self.add_paths(files)

    def add_paths(self, paths: Sequence[str | Path]) -> bool:
        """把一批文件交给后台线程解析入库（UI 线程只接进度与结果）。

        Args:
            paths: 待入库的文件路径。

        Returns:
            ``True`` 表示这批活已经开跑（已有一批在跑 / 资料库打不开时返回 ``False``）。
        """
        if not paths:
            return False
        if self._ingest_worker is not None and self._ingest_worker.isRunning():
            self.status_label.setText("上一批资料还在解析，等它跑完再加")
            return False
        try:
            index = self._ensure_index()
        except LibraryError as err:
            self.status_label.setText(f"资料库不可用：{err}")
            return False

        self._ingest_failures = []
        self.upload_button.setEnabled(False)
        self.status_label.setText(f"准备解析 {len(paths)} 份资料…")
        worker = IngestWorker(index, paths, parent=self)
        worker.progress.connect(self._on_ingest_progress)
        worker.added.connect(self._on_ingest_added)
        worker.failed_item.connect(self._on_ingest_failed)
        worker.done.connect(self._on_ingest_done)
        self._ingest_worker = worker
        worker.start()
        return True

    def _on_ingest_progress(self, position: int, total: int, name: str) -> None:
        """入库进度（每份文件一条；文件名可能很长，截断显示）。"""
        self.status_label.setText(f"正在解析 {position}/{total}：{_clip(name, 32)}…")

    def _on_ingest_added(self, document: Document) -> None:
        """一份资料入库成功：先更新一行状态，整批结束时统一刷新列表。"""
        self.status_label.setText(
            f"已入库：{_clip(document.title, 32)}（{_chars_text(document.char_count)}）"
        )

    def _on_ingest_failed(self, failure: IngestFailure) -> None:
        """一份资料失败：记下分类文案，整批结束时一并展示。"""
        self._ingest_failures.append(failure)

    def _on_ingest_done(self, added: int, failed: int) -> None:
        """整批收尾：恢复按钮、刷新列表、把错误分级文案写进状态行。"""
        self.upload_button.setEnabled(True)
        self.refresh_documents()
        parts = [f"已入库 {added} 份"]
        if failed:
            parts.append(f"{failed} 份失败")
        detail = ""
        if self._ingest_failures:
            first = self._ingest_failures[0]
            detail = f"：{_clip(Path(first.path).name, 24)} {first.message}"
        self.status_label.setText(" · ".join(parts) + detail)
        self.ingest_finished.emit(added, failed)

    # ---------- 检索 ----------

    @staticmethod
    def _input_row(edit: QWidget, button: QPushButton) -> tuple[QWidget, QGridLayout]:
        """「输入框 + 按钮」一行（compact 时按钮换到第二行，不会被右侧裁掉）。"""
        holder = QWidget()
        grid = QGridLayout(holder)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.addWidget(edit, 0, 0)
        grid.addWidget(button, 0, 1)
        grid.setColumnStretch(0, 1)
        return holder, grid

    def _build_search_card(self) -> QFrame:
        """检索卡：输入框 + 「检索」+ 结果片段列表。"""
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(8)
        layout.addWidget(make_label("检索资料", "CardTitle"))
        layout.addWidget(
            make_label(
                "中文按字切分 + FTS5 全文检索，命中的原文片段直接给你看",
                "CardSubtitle",
                wrap=True,
            )
        )
        layout.addWidget(make_divider())

        self.search_input = LineEdit(card)
        self.search_input.setObjectName("FormInput")
        self.search_input.setPlaceholderText("输入关键词，例如「鲁菜的特点」")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.returnPressed.connect(lambda: self.search())
        self.search_button = make_push_button("检索", "SecondaryButton")
        self.search_button.clicked.connect(lambda: self.search())
        self.search_row, self.search_grid = self._input_row(
            self.search_input, self.search_button
        )
        layout.addWidget(self.search_row)
        layout.addWidget(make_divider())

        self.hit_rows_box = QVBoxLayout()
        self.hit_rows_box.setContentsMargins(0, 2, 0, 2)
        self.hit_rows_box.setSpacing(6)
        layout.addLayout(self.hit_rows_box)
        self.result_hint = make_label(
            "输入关键词后点「检索」：结果只来自你导入的资料。", "Muted", wrap=True
        )
        layout.addWidget(self.result_hint)
        self.search_card = card
        return card

    def _doc_title(self, doc_id: str) -> str:
        """按文档 id 找标题（找不到就说「资料」，不编标题）。"""
        for document in self.documents:
            if document.id == doc_id:
                return document.title
        return "资料"

    def _hit_row(self, hit: SearchHit) -> QWidget:
        """一条检索命中 → 一行「《标题》 片段」。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        title = make_label(_clip(self._doc_title(hit.chunk.doc_id), 16), "CardTitle")
        title.setFixedWidth(150)
        layout.addWidget(title, 0)
        layout.addWidget(make_label(_clip(hit.snippet, 120), "Muted", wrap=True), 1)
        return row

    def _clear_hit_rows(self) -> None:
        """清空检索结果行。"""
        for row in self.hit_rows:
            self.hit_rows_box.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.hit_rows.clear()

    def search(self, query: str | None = None) -> list[SearchHit]:
        """检索资料库并刷新结果列表；零命中给明确文案。

        Args:
            query: 关键词；``None`` 取输入框内容。

        Returns:
            命中的片段（按相关度倒序）。
        """
        text = (self.search_input.text() if query is None else str(query)).strip()
        self._clear_hit_rows()
        self.hits = []
        if not text:
            self.result_hint.setText("先输入关键词：检索只在本地资料库里做，不联网。")
            return []
        try:
            hits = self._ensure_index().search(text, limit=DEFAULT_SEARCH_LIMIT)
        except LibraryError as err:
            self.result_hint.setText(f"资料库不可用：{err}")
            return []
        self.hits = list(hits)
        for hit in self.hits:
            row = self._hit_row(hit)
            self.hit_rows_box.addWidget(row)
            self.hit_rows.append(row)
        if not self.hits:
            self.result_hint.setText(
                f"没有找到包含「{_clip(text, 24)}」的片段：换个关键词，或先添加资料。"
            )
        else:
            self.result_hint.setText(f"命中 {len(self.hits)} 段资料（按相关度排序）")
        return self.hits

    # ---------- 问答（后台线程 + 假客户端可注入） ----------

    def _build_qa_card(self) -> QFrame:
        """问答卡：问题输入 + 「提问」+ 回答正文 + 引用列表 + AI 状态提示。"""
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(8)
        layout.addWidget(make_label("资料问答（带引用）", "CardTitle"))
        layout.addWidget(
            make_label(
                "回答只依据你的资料并用 [n] 标出处；找不到依据时明说，不编答案",
                "CardSubtitle",
                wrap=True,
            )
        )
        layout.addWidget(make_divider())

        self.ai_hint_label = make_label(NO_AI_HINT, "Muted", wrap=True)
        layout.addWidget(self.ai_hint_label)

        self.question_input = LineEdit(card)
        self.question_input.setObjectName("FormInput")
        self.question_input.setPlaceholderText("就资料内容提一个问题（Ctrl+Enter 提交）")
        self.question_input.setClearButtonEnabled(True)
        self.question_input.returnPressed.connect(lambda: self.ask())
        self.ask_button = make_push_button("提问", "PrimaryButton", FluentIcon.SEND)
        self.ask_button.clicked.connect(lambda: self.ask())
        self.ask_row, self.ask_grid = self._input_row(self.question_input, self.ask_button)
        layout.addWidget(self.ask_row)
        # Ctrl+Enter 也能提交（需求点名要这个快捷键；两种写法都收，覆盖小键盘 Enter）
        for sequence in ("Ctrl+Return", "Ctrl+Enter"):
            shortcut = QShortcut(QKeySequence(sequence), self.question_input)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(lambda: self.ask())

        layout.addWidget(make_divider())
        self.answer_status = make_label("还没有提问", "Muted", wrap=True)
        layout.addWidget(self.answer_status)
        self.answer_view = QPlainTextEdit(card)
        self.answer_view.setObjectName("LogView")
        self.answer_view.setReadOnly(True)
        self.answer_view.setFont(mono_font(12))
        self.answer_view.setMinimumHeight(150)
        self.answer_view.setMaximumHeight(320)
        self.answer_view.setPlaceholderText("回答正文会显示在这里（含 [n] 引用编号）")
        layout.addWidget(self.answer_view)

        self.citations_box = QVBoxLayout()
        self.citations_box.setContentsMargins(0, 0, 0, 0)
        self.citations_box.setSpacing(4)
        layout.addLayout(self.citations_box)
        self.qa_card = card
        return card

    def reload_ai_config(self) -> AiConfig:
        """重读 ``ai.json`` 并刷新提示行（设置页保存后会调它，不必重启）。"""
        config = load_ai_config(self._ai_config_path)
        if config.is_ready:
            masked = config.masked() or "未填（本地服务可不填）"
            self.ai_hint_label.setText(
                f"AI 已启用：{config.chat_model} · 密钥 {masked} · 资料仍只在本地检索"
            )
        else:
            self.ai_hint_label.setText(NO_AI_HINT)
        return config

    def ask(self, question: str | None = None) -> bool:
        """提问：后台线程跑 :func:`core.ai.answer`，回答用信号回主线程渲染。

        Args:
            question: 问题；``None`` 取输入框内容。

        Returns:
            ``True`` 表示已经开跑（空问题 / 上一次还没回来时返回 ``False``）。
        """
        text = (self.question_input.text() if question is None else str(question)).strip()
        if not text:
            self.answer_status.setText("先输入问题：我只回答与资料库内容相关的问题。")
            return False
        if self._ask_worker is not None and self._ask_worker.isRunning():
            return False
        config = self.reload_ai_config()
        self.ask_button.setEnabled(False)
        self.ask_button.setText("思考中…")
        self.answer_status.setText("正在检索资料并生成回答…")
        self.answer_view.setPlainText("")
        self._clear_citation_rows()
        worker = AsyncWorker(lambda: self._answer_coro(text, config), parent=self)
        worker.done.connect(self._on_answer)
        worker.failed.connect(self._on_answer_failed)
        worker.finished.connect(self._on_ask_finished)
        self._ask_worker = worker
        worker.start()
        return True

    async def _answer_coro(self, question: str, config: AiConfig) -> RagAnswer:
        """在线程里跑的协程：有客户端工厂就注入（测试），否则让 core.ai 自建。"""
        client = self._client_factory(config) if self._client_factory is not None else None
        try:
            return await answer(question, self._ensure_index(), config, client=client)
        finally:
            if client is not None:
                await client.aclose()

    def _answer_text(self, result: RagAnswer) -> str:
        """回答正文：拒答 / 离线 / 正常三条路径各给一个明确抬头。"""
        lines: list[str] = []
        if result.refused:
            lines.append(REFUSED_ANSWER_HEAD)
            if result.text and result.text not in {REFUSED_ANSWER_HEAD, ""}:
                lines.extend(["", result.text])
            return "\n".join(lines)
        if result.offline:
            lines.append(OFFLINE_ANSWER_HEAD)
            body = result.text or ""
            if body.startswith(OFFLINE_NOTICE):
                body = body[len(OFFLINE_NOTICE) :].lstrip()
            if body:
                lines.extend(["", body])
            return "\n".join(lines)
        lines.append(result.text or "")
        if result.model:
            lines.extend(["", f"— {result.model}"])
        return "\n".join(lines).strip()

    def _on_answer(self, result: object) -> None:
        """回答就绪（主线程）：渲染正文 + 引用，并把状态行改成结论。"""
        if not isinstance(result, RagAnswer):
            self.answer_status.setText("回答数据不对，已忽略")
            return
        self.answer_view.setPlainText(self._answer_text(result))
        self._render_citations(result)
        if result.refused:
            self.answer_status.setText("没有足够依据就不作答：先补充资料，或换个问法")
        elif result.offline:
            self.answer_status.setText(
                f"AI 未启用（未联网）· 返回检索片段 {len(result.citations)} 条"
            )
        else:
            self.answer_status.setText(
                f"回答已生成 · 引用 {len(result.citations)} 条 · 用到资料 {result.used_context_chars} 字"
            )
        self.answer_ready.emit(result)

    def _clear_citation_rows(self) -> None:
        """清空引用列表。"""
        for row in self.citation_rows:
            self.citations_box.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.citation_rows.clear()

    def _render_citations(self, result: RagAnswer) -> None:
        """引用列表：``[1] 标题 · 片段``（没有引用时明说没有，不留空白）。"""
        self._clear_citation_rows()
        if not result.citations:
            note = make_label("（本次回答没有引用资料片段）", "Muted", wrap=True)
            self.citations_box.addWidget(note)
            self.citation_rows.append(note)
            return
        for citation in result.citations:
            title = citation.title or "资料"
            text = f"[{citation.ref}] 《{title}》 · {_clip(citation.snippet, 60)}"
            label = make_label(text, "Muted", wrap=True)
            self.citations_box.addWidget(label)
            self.citation_rows.append(label)

    def _on_answer_failed(self, kind: str, message: str) -> None:
        """问答失败：错误分类写进状态行与正文（每种错误的下一步已由内核分类给出）。"""
        label = ASK_ERROR_LABELS.get(kind, "问答失败")
        self.answer_status.setText(f"{label}：{message}")
        self.answer_view.setPlainText(
            f"{label}\n\n{message}\n\n先在「设置 → AI 服务」里检查配置后重试；资料检索本身不受影响。"
        )
        self.answer_failed.emit(kind, message)

    def _on_ask_finished(self) -> None:
        """问答线程收尾：恢复按钮（无论成功失败都要恢复，否则按钮会永远禁用）。"""
        self.ask_button.setEnabled(True)
        self.ask_button.setText("提问")

    # ---------- 生命周期 ----------

    def shutdown(self, timeout_ms: int = 3000) -> None:
        """关窗时等后台线程收尾（QThread 还在跑就被回收会直接崩）。

        Args:
            timeout_ms: 最多等多久（入库一份大 PDF 可能要几秒；超时就不等了，
                交给进程退出，不让关窗卡死）。
        """
        for worker in (self._ingest_worker, self._ask_worker):
            if worker is not None and worker.isRunning():
                worker.wait(timeout_ms)

    # ---------- 自适应 ----------

    def apply_breakpoint(self, mode: str) -> None:
        """compact：检索 / 提问的按钮换到输入框下面；其余档位保持一行。"""
        compact = mode == BP_COMPACT
        self._place_input_row(self.search_grid, self.search_input, self.search_button, compact)
        self._place_input_row(self.ask_grid, self.question_input, self.ask_button, compact)

    @staticmethod
    def _place_input_row(
        grid: QGridLayout, edit: QWidget, button: QPushButton, compact: bool
    ) -> None:
        """把「输入框 + 按钮」按档位重排（同一控件换格前先从旧格摘掉）。"""
        grid.removeWidget(edit)
        grid.removeWidget(button)
        grid.addWidget(edit, 0, 0)
        if compact:
            grid.addWidget(
                button,
                1,
                0,
                alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )
        else:
            grid.addWidget(button, 0, 1)
