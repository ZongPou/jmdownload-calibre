"""下载对话框：ID/链接输入、实时解析预览、环境探测、下载进度与日志。

下载走 worker.DownloadWorker（子进程桥调用系统 Python 的 jmcomic），
本类只负责 UI 状态机、事件展示与会话日志（一键复制，供排障反馈）。
进度条双模式：拿到总页数（meta.total_images）后为百分比模式，否则 busy。

线程生命周期（防闪退）：worker 无 Qt parent；finished 同时连接
on_worker_finished（UI 复位）与 deleteLater（Qt 事件循环安全删除）；
结束后 Python 引用保留在 self._worker，直到下次下载覆盖。
"""

from datetime import datetime
import base64

from qt.core import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QCheckBox,
    QPushButton,
    QTimer,
    QVBoxLayout,
    pyqtSignal,
    QThread,
    QEvent,
    QListWidget, QListWidgetItem, QLineEdit, QMessageBox, Qt, QSize, QPixmap, QAbstractItemView,
    QWidget, QSizePolicy,
)

from calibre_plugins.jmcomic2calibre.common import describe_probe, parse_album_ids
from calibre_plugins.jmcomic2calibre.config import prefs
from calibre_plugins.jmcomic2calibre.common import parse_chapter_range, chapter_label, selection_key, download_title

LOG_MAX_LINES = 3000  # 日志缓冲上限（超出丢弃最旧的）


class TaskRow(QWidget):
    """每条任务内的封面、文字及直接操作入口。"""

    def __init__(self, dialog, task):
        super().__init__()
        self.setAutoFillBackground(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 5, 6, 5)
        self.check = QCheckBox()
        self.check.setAccessibleName("勾选下载 " + task["id"])
        self.check.setChecked(True)
        self.check.toggled.connect(lambda checked: dialog.set_task_checked(task, checked))
        layout.addWidget(self.check)
        self.cover = QLabel()
        self.cover.setFixedSize(48, 68)
        self.cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.cover)
        text = QVBoxLayout()
        text.setSpacing(1)
        self.title = QLabel()
        self.detail = QLabel()
        self.status = QLabel()
        for label in (self.title, self.detail, self.status):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            text.addWidget(label)
        layout.addLayout(text, 1)
        self.edit_button = QPushButton("修改")
        self.edit_button.setAutoDefault(False)
        self.edit_button.setToolTip("编辑此漫画的下载章节")
        self.edit_button.clicked.connect(lambda: dialog.edit_task(task))
        layout.addWidget(self.edit_button)
        self.remove_button = QPushButton("×")
        self.remove_button.setAutoDefault(False)
        self.remove_button.setFixedWidth(30)
        self.remove_button.setToolTip("移除任务；正在下载的任务会取消下载")
        self.remove_button.clicked.connect(lambda: dialog.remove_task(task))
        layout.addWidget(self.remove_button)

    def update_task(self, task):
        title = task.get("ingest_meta", {}).get("title") or task.get("meta", {}).get("title", task["id"])
        self.title.setText(title)
        self.title.setToolTip(title)
        self.detail.setText("ID %s · %s" % (task["id"], task.get("label", "正在获取章节与封面")))
        self.status.setText(task["state"])
        self.status.setToolTip(task.get("error", ""))
        parsing = task["state"] in ("待读取章节", "读取章节中")
        self.edit_button.setText("解析中" if parsing else "编辑")
        self.edit_button.setEnabled(task["state"] in ("等待中", "完成", "已跳过"))
        self.check.setEnabled(parsing or task["state"] == "等待中")
        pixmap = task.get("cover")
        if pixmap is not None and not pixmap.isNull():
            self.cover.setPixmap(pixmap.scaled(48, 68, Qt.AspectRatioMode.KeepAspectRatio,
                                              Qt.TransformationMode.SmoothTransformation))
        else:
            self.cover.setText("暂无\n封面")


class ChapterDialog(QDialog):
    def __init__(self, parent, meta, selected=None):
        super().__init__(parent)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setWindowTitle("选择下载章节")
        self.resize(500, 540)
        self.chapters = meta["chapters"]
        layout = QVBoxLayout(self)
        title = QLabel("%s\nID %s · 共 %d 集" % (meta["title"], meta["album_id"], len(self.chapters)))
        title.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(title)
        layout.addWidget(QLabel("批量选择章节（例如 1-10、12、15-18）"))
        row = QHBoxLayout()
        self.range_edit = QLineEdit()
        self.range_edit.setPlaceholderText("输入章节范围，例如 1-10")
        row.addWidget(self.range_edit)
        apply_button = QPushButton("应用范围")
        apply_button.clicked.connect(self.apply_range)
        row.addWidget(apply_button)
        layout.addLayout(row)
        tools = QHBoxLayout()
        for label, checked in (("全选", True), ("清空", False)):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, value=checked: self.select_all(value))
            tools.addWidget(button)
        layout.addLayout(tools)
        self.list = QListWidget()
        for chapter in self.chapters:
            item = QListWidgetItem("第 %d 集　%s" % (chapter["number"], chapter["title"]))
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if selected and chapter["id"] in selected else Qt.CheckState.Unchecked)
            self.list.addItem(item)
        self.list.itemChanged.connect(self.update_count)
        layout.addWidget(self.list)
        self.count = QLabel()
        layout.addWidget(self.count)
        buttons = QHBoxLayout()
        self.skip_button = QPushButton("取消")
        self.skip_button.clicked.connect(self.reject)
        buttons.addWidget(self.skip_button)
        self.confirm = QPushButton("保存章节")
        self.confirm.clicked.connect(self.accept)
        buttons.addWidget(self.confirm)
        layout.addLayout(buttons)
        self.update_count()

    def selected_ids(self):
        return [c["id"] for i, c in enumerate(self.chapters)
                if self.list.item(i).checkState() == Qt.CheckState.Checked]

    def update_count(self, *_):
        n = len(self.selected_ids())
        self.count.setText("已选 %d / %d 集" % (n, len(self.chapters)))
        self.confirm.setEnabled(n > 0)

    def select_all(self, checked):
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)

    def apply_range(self):
        try:
            numbers = set(parse_chapter_range(self.range_edit.text(), len(self.chapters)))
        except ValueError as exc:
            QMessageBox.warning(self, "章节范围无效", str(exc))
            return
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(Qt.CheckState.Checked if i + 1 in numbers else Qt.CheckState.Unchecked)


class ProbeThread(QThread):
    """后台跑环境探测，避免阻塞界面。"""

    done = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.custom_path = prefs["python_path"]

    def run(self):
        from calibre_plugins.jmcomic2calibre.common import doctor

        self.done.emit(doctor(self.custom_path))


class DownloadDialog(QDialog):

    def __init__(self, parent, plugin):
        # 独立顶层窗口：章节选择只锁住本窗口，不锁住 Calibre 主窗口。
        QDialog.__init__(self, None)
        self.plugin = plugin
        self.gui = plugin.gui  # calibre 主窗口引用（书库刷新用）
        self._probe = None
        self._worker = None
        self._downloading = False
        self._python_cmd = None  # doctor 探测到的解释器命令
        self._album_start_text = ""
        self._total_images = 0  # 当前本的预期图片总数（meta 事件带来）
        self._log_lines = []  # 会话日志（带时间戳，供一键复制）
        self._tasks = []
        self._prepare = None
        self._prepare_busy = False
        self._preparing_task = None
        self._selection_open = False
        self._closing = False
        self._active_task = None
        self._shutdown_requested = False
        self._shutdown_parent = parent
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowMinimizeButtonHint
                            | Qt.WindowType.WindowMaximizeButtonHint | Qt.WindowType.WindowCloseButtonHint)
        self.setWindowModality(Qt.WindowModality.NonModal)
        if parent is not None:
            parent.installEventFilter(self)
        # 两个封面槽独立于章节预读。finished 后保留引用，到槽位下次启动时覆盖。
        self._cover_slots = [{"worker": None, "busy": False}, {"worker": None, "busy": False}]

        self.setWindowTitle("JMdownload 下载")
        self.setMinimumWidth(660)

        layout = QVBoxLayout(self)

        self.status_label = QLabel("正在检测运行环境（Python / jmcomic）…")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        layout.addWidget(QLabel("每行一个漫画 ID 或网页链接："))
        self.input_edit = QPlainTextEdit()
        self.input_edit.setMaximumHeight(110)
        self.input_edit.setPlaceholderText(
            "例如：\n350234\nhttps://18comic.vip/album/350234/"
        )
        self.input_edit.textChanged.connect(self.update_preview)
        layout.addWidget(self.input_edit)
        self.add_button = QPushButton("添加")
        self.add_button.setEnabled(False)
        self.add_button.clicked.connect(self.on_add_clicked)
        layout.addWidget(self.add_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self.preview_label = QLabel("")
        self.preview_label.setWordWrap(True)
        layout.addWidget(self.preview_label)
        layout.addWidget(QLabel("下载队列（下载中可继续添加 ID）"))
        self.queue_list = QListWidget()
        self.queue_list.setIconSize(QSize(48, 68))
        self.queue_list.setMinimumHeight(220)
        self.queue_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        layout.addWidget(self.queue_list)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)  # 不确定进度（busy）
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

        buttons = QHBoxLayout()
        self.copy_log_button = QPushButton("复制日志")
        self.copy_log_button.setToolTip(
            "复制本次会话的操作日志到剪贴板（报障时请粘贴给开发者）"
        )
        self.copy_log_button.clicked.connect(self.copy_log)
        buttons.addWidget(self.copy_log_button)
        buttons.addStretch(1)
        self.download_button = QPushButton("下载勾选内容")
        self.download_button.setEnabled(False)
        self.download_button.clicked.connect(self.on_download_clicked)
        buttons.addWidget(self.download_button)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.reject)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

        self._log("对话框已打开（插件 v%s）" % self._version_text())
        self.start_probe()

    # ---- 日志 ----

    def _version_text(self) -> str:
        version = getattr(self.plugin, "version", None) or (0, 0, 0)
        return ".".join(str(x) for x in version)

    def _log(self, message: str) -> None:
        """追加一行会话日志（多行消息按行拆分），超出上限丢弃最旧的。"""
        stamp = datetime.now().strftime("%H:%M:%S")
        for line in str(message).splitlines() or [""]:
            self._log_lines.append("[%s] %s" % (stamp, line))
        if len(self._log_lines) > LOG_MAX_LINES:
            del self._log_lines[:-LOG_MAX_LINES]

    def copy_log(self):
        """把会话日志（含环境头信息）复制到剪贴板。"""
        try:
            from calibre.constants import __version__ as calibre_version
        except Exception:
            calibre_version = "未知"
        header = [
            "JMdownload 日志",
            "插件版本: %s | calibre 版本: %s" % (self._version_text(), calibre_version),
            "系统: Windows | 导出时间: %s"
            % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "-" * 48,
        ]
        body = self._log_lines or ["（本次会话暂无日志）"]
        QApplication.clipboard().setText("\n".join(header + body))
        self._log("日志已复制到剪贴板（%d 行）" % len(body))
        self.copy_log_button.setText("已复制 ✓")
        QTimer.singleShot(1500, lambda: self.copy_log_button.setText("复制日志"))

    # ---- 环境探测 ----

    def start_probe(self):
        if self._probe is not None and self._probe.isRunning():
            return
        self.status_label.setText("正在检测运行环境（Python / jmcomic）…")
        self._probe = ProbeThread(self)
        self._probe.done.connect(self.on_probe_done)
        self._probe.start()

    def on_probe_done(self, result):
        text = describe_probe(result)
        self.status_label.setText(text)
        self._log(text)
        if result and result.get("ok") and result.get("cmd"):
            self._python_cmd = list(result["cmd"])
        self._probe = None
        self.update_preview()

    # ---- 输入解析预览 ----

    def update_preview(self):
        ids, errors = parse_album_ids(self.input_edit.toPlainText())
        parts = []
        if ids:
            parts.append("已识别 %d 个 ID：%s" % (len(ids), ", ".join(ids)))
        if errors:
            shown = "；".join(errors[:5])
            more = "（还有 %d 行）" % (len(errors) - 5) if len(errors) > 5 else ""
            parts.append("无法识别：%s%s" % (shown, more))
        self.preview_label.setText("\n".join(parts))
        self.add_button.setEnabled(bool(ids) and bool(self._python_cmd) and not errors)

    # ---- 下载 ----

    def on_add_clicked(self):
        ids, _errors = parse_album_ids(self.input_edit.toPlainText())
        if not ids or _errors:
            return
        if not self._python_cmd:
            self.status_label.setText("环境未就绪，请先等待检测通过。")
            self.start_probe()
            return
        for album_id in ids:
            if any(t["id"] == album_id and t["state"] not in ("完成", "失败", "已取消", "已跳过") for t in self._tasks):
                self._log("队列中已存在，跳过重复添加：" + album_id)
                continue
            item = QListWidgetItem()
            item.setSizeHint(QSize(560, 82))
            self.queue_list.addItem(item)
            task = {"id": album_id, "state": "待读取章节", "item": item,
                    "db": self.gui.current_db}
            self._tasks.append(task)
            self._render_task(task)
        self.input_edit.clear()
        self._start_prepare()

    def _render_task(self, task):
        if task.get("removed"):
            return
        if "row" not in task:
            task["item"].setSizeHint(QSize(560, 82))
            task["row"] = TaskRow(self, task)
            self.queue_list.setItemWidget(task["item"], task["row"])
        task["row"].update_task(task)
        self.update_download_button()

    def remove_task(self, task):
        if task.get("removed"):
            return
        state = task["state"]
        if task is self._active_task and self._downloading and state == "下载中":
            self.cancel_current()
        elif state == "读取章节中" and task is self._preparing_task and self._prepare_busy:
            self._prepare.cancel()
        for slot in self._cover_slots:
            if slot["busy"] and slot["worker"].queue_task is task:
                slot["worker"].cancel()
        task["removed"] = True
        if task is not self._active_task:
            task["state"] = "已取消"
        self._tasks = [t for t in self._tasks if t is not task]
        row = self.queue_list.row(task["item"])
        if row >= 0:
            self.queue_list.removeItemWidget(task["item"])
            self.queue_list.takeItem(row)
        widget = task.pop("row", None)
        if widget is not None:
            widget.deleteLater()
        self._log("移除队列任务：" + task["id"])
        self.update_download_button()
        self._start_next()
        self._start_prepare()

    def _apply_selection(self, task, selected):
        chapters = task["meta"]["chapters"]
        numbers = [c["number"] for c in chapters if c["id"] in selected]
        label = "全部 %d 集" % len(chapters) if len(selected) == len(chapters) else "第 %s 集" % chapter_label(numbers)
        ingest_meta = {"selection_key": selection_key(task["id"], chapters, selected),
                       "title": download_title(task["meta"]["title"], numbers, task["id"])}
        task.update(state="等待中", selected=selected, label=label, ingest_meta=ingest_meta)

    def edit_task(self, task):
        previous_state = task["state"]
        if self._selection_open or task.get("removed") or previous_state not in ("等待中", "完成", "已跳过"):
            return
        self._selection_open = True
        task["state"] = "修改章节中"
        self._render_task(task)
        try:
            dialog = ChapterDialog(self, task["meta"], task["selected"])
            dialog.setWindowTitle("修改下载章节")
            dialog.confirm.setText("保存修改")
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._apply_selection(task, dialog.selected_ids())
                if previous_state != "等待中":
                    task["row"].check.setChecked(True)
                self._log("修改队列章节：%s · %s" % (task["id"], task["label"]))
            else:
                task["state"] = previous_state
        finally:
            self._selection_open = False
            self._render_task(task)
            self._start_next()

    def _start_prepare(self):
        if self._closing or self._prepare_busy:
            return
        task = next((t for t in self._tasks if t["state"] == "待读取章节"), None)
        if task is None:
            return
        from calibre_plugins.jmcomic2calibre.worker import PrepareWorker
        self._prepare_busy = True
        self._preparing_task = task
        task["state"] = "读取章节中"
        self._render_task(task)
        self._prepare = PrepareWorker([task["id"]], self._python_cmd, None)
        self._prepare.queue_task = task
        self._prepare.message_received.connect(self._on_prepared)
        self._prepare.finished.connect(self._prepare_finished)
        self._prepare.finished.connect(self._prepare.deleteLater)
        self._prepare.start()

    def _prepare_finished(self):
        self._prepare_busy = False
        self._start_prepare()

    def _on_prepared(self, ev):
        if self._closing:
            return
        if ev["event"] == "log":
            self._log(ev.get("message", ""))
            return
        task = getattr(self.sender(), "queue_task", None) or self._preparing_task
        if task is None:
            task = next((t for t in self._tasks if t["id"] == ev["album_id"] and t["state"] == "读取章节中"), None)
        if task is None or task["state"] != "读取章节中":
            return  # 已取消的预读结果不得复活任务，也不能匹配到同 ID 的新任务。
        if ev["event"] == "prepare_error":
            task.update(state="失败", error=ev["message"], label="读取失败，可重新添加")
            self._log("读取章节失败 %s: %s" % (task["id"], ev["message"]))
        else:
            task.update(meta=ev["meta"], state="等待中", cover_state="pending")
            chapters = task["meta"]["chapters"]
            if len(chapters) <= int(prefs["auto_download_chapters"]):
                self._apply_selection(task, [c["id"] for c in chapters])
            else:
                task.update(selected=[], label="请编辑并选择章节")
            if ev.get("cover"):
                pixmap = QPixmap()
                pixmap.loadFromData(base64.b64decode(ev["cover"]))
                if not pixmap.isNull():
                    task.update(cover=pixmap, cover_state="ready")
        self._render_task(task)
        self._start_next()
        self._start_cover_jobs()

    def _start_cover_jobs(self):
        if self._closing:
            return
        from calibre_plugins.jmcomic2calibre.worker import CoverWorker
        for slot in self._cover_slots:
            if slot["busy"]:
                continue
            task = next((t for t in self._tasks if t.get("cover_state") == "pending"
                         and t["state"] not in ("已取消", "已跳过", "失败")), None)
            if task is None:
                return
            task["cover_state"] = "loading"
            worker = CoverWorker([task["id"]], self._python_cmd, None)
            worker.queue_task = task
            slot.update(worker=worker, busy=True)
            worker.message_received.connect(self._on_cover_event)
            worker.finished.connect(self._cover_finished)
            worker.finished.connect(worker.deleteLater)
            worker.start()

    def _cover_finished(self):
        sender = self.sender()
        for slot in self._cover_slots:
            if slot["worker"] is sender:
                slot["busy"] = False
                break
        self._start_cover_jobs()

    def _on_cover_event(self, ev, task=None):
        task = task or getattr(self.sender(), "queue_task", None)
        if self._closing or task is None or task.get("removed"):
            return
        if ev["event"] == "cover_error":
            task["cover_state"] = "failed"
            self._log("封面读取失败 %s（不影响下载）：%s" % (task["id"], ev["message"]))
            return
        pixmap = QPixmap()
        pixmap.loadFromData(base64.b64decode(ev["cover"]))
        if pixmap.isNull():
            task["cover_state"] = "failed"
            self._log("封面图片无法显示：" + task["id"])
            return
        task.update(cover=pixmap, cover_state="ready")
        self._render_task(task)

    def _checked_tasks(self):
        return [task for task in self._tasks if task["state"] == "等待中"
                and task.get("selected") and task["row"].check.isChecked()]

    def set_task_checked(self, task, checked):
        if not checked:
            task["requested"] = False
        self.update_download_button()

    def update_download_button(self):
        self.download_button.setEnabled(any(not task.get("requested") for task in self._checked_tasks()))

    def on_download_clicked(self):
        for task in self._checked_tasks():
            task["requested"] = True
        self.update_download_button()
        self._start_next()

    def _start_next(self):
        if self._closing or self._downloading:
            return
        task = next((t for t in self._tasks if t.get("requested")
                     and t["state"] in ("等待中", "修改章节中")), None)
        if not task or task["state"] != "等待中":
            return
        from calibre_plugins.jmcomic2calibre.worker import DownloadWorker
        task["requested"] = False
        ids = [task["id"]]
        self._active_task = task
        task["state"] = "下载中"
        self._render_task(task)

        # worker 不设 parent：QThread 带父对象时，若线程未结束就被级联
        # 销毁会硬崩（"Destroyed while thread is still running"）。
        # 生命周期：finished → on_worker_finished（UI 复位）+ deleteLater
        #（Qt 事件循环安全删除）；Python 引用保留到下次下载覆盖。
        self._worker = DownloadWorker(
            ids, self._python_cmd, task.get("db", self.gui.current_db), selection=task
        )
        self._worker.message_received.connect(self.on_worker_event)
        self._worker.finished.connect(self.on_worker_finished)
        self._worker.finished.connect(self._worker.deleteLater)
        self.set_downloading_ui(True)
        self.status_label.setText("正在启动下载引擎…")
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(True)
        self._log(
            "启动下载：%s（解释器: %s，临时目录: %s）"
            % (
                "、".join(ids),
                " ".join(self._python_cmd),
                prefs["work_dir"] or "系统默认",
            )
        )
        self._worker.start()

    def set_downloading_ui(self, downloading: bool):
        self._downloading = downloading

    def cancel_current(self):
        if self._downloading:
            self._worker.cancel()
            if self._active_task:
                self._active_task["state"] = "取消中"
                self._render_task(self._active_task)
            self.status_label.setText("正在取消当前任务…")
            self._log("用户请求取消当前任务，队列中的其他任务保留")

    def on_worker_event(self, ev):
        kind = ev.get("event")
        if kind == "album_start":
            self._album_start_text = "正在下载 %s…" % ev.get("album_id")
            self._total_images = 0
            self.status_label.setText(self._album_start_text)
            self.progress_bar.setFormat("%p%")
            self.progress_bar.setRange(0, 0)  # 元数据未到，先 busy
        elif kind == "meta":
            title = ev.get("title", "")
            authors = "、".join(ev.get("authors") or [])
            head = "《%s》" % title if title else ev.get("album_id", "")
            if authors:
                head += "（%s）" % authors
            self._album_start_text = "正在下载 %s …" % head
            self.status_label.setText(self._album_start_text)
            self._total_images = int(ev.get("total_images") or 0)
            self._log(
                "元数据：《%s》 作者: %s 标签: %s 总页数: %s"
                % (
                    title,
                    authors or "未知",
                    "、".join(ev.get("tags") or []) or "无",
                    self._total_images or "未知",
                )
            )
            if self._total_images > 0:
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(0)
            else:
                self.progress_bar.setRange(0, 0)
        elif kind == "chapter_complete":
            if not self._total_images and self.progress_bar.maximum() > 0:
                self.progress_bar.setValue(min(self.progress_bar.maximum(), ev["chapter_images"]))
                self.status_label.setText("已完成 %s/%s 集" % (
                    ev["chapter_index"], ev["chapters_total"]))
        elif kind == "pages_known":
            total = int(ev.get("total") or 0)
            self._total_images = total
            if total:
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setFormat("%p%")
                self.progress_bar.setValue(min(100, 100 * int(ev.get("images") or 0) // total))
            elif ev.get("chapter_total"):
                self.progress_bar.setRange(0, ev["chapter_total"])
                self.progress_bar.setValue(0)
                self.progress_bar.setFormat("第 %s 集 · %%v/%%m 页" % ev["chapter_number"])
                self.status_label.setText("正在下载所选第 %s/%s 集" % (
                    ev["chapters_ready"], ev["chapters_total"]))
            self._log("章节页数已读取 %s/%s 集，已知 %s 页%s" % (
                ev["chapters_ready"], ev["chapters_total"], ev["known_pages"],
                "（总页数已确定）" if total else "（继续下载，待后续章节确定总页数）"))
        elif kind == "progress":
            n = int(ev.get("images") or 0)
            total = int(ev.get("total") or self._total_images or 0)
            percent = ev.get("percent")
            if total > 0:
                self.status_label.setText(
                    "%s 已下载 %d/%d 张（%s%%）"
                    % (self._album_start_text, n, total, percent)
                )
                if percent is not None:
                    self.progress_bar.setValue(min(100, int(percent)))
            elif ev.get("chapter_total"):
                self.progress_bar.setValue(min(ev["chapter_images"], ev["chapter_total"]))
                self.status_label.setText("所选第 %s/%s 集 · 已下载 %s 张图片" % (
                    ev["chapter_index"], ev["chapters_total"], n))
            elif self.progress_bar.maximum() == 0:
                self.status_label.setText(
                    "%s 已下载 %d 张图片" % (self._album_start_text, n)
                )
        elif kind == "log":
            # jmcomic 噪音输出 / worker 调试信息：记入日志（不进状态行）
            for line in str(ev.get("message", "")).splitlines():
                if line.strip():
                    self._log(line)
        elif kind == "downloaded":
            self.status_label.setText(
                "%s 下载完成：%s 张图片" % (self._album_start_text, ev.get("images", "?"))
            )
            self._log(
                "下载完成：%s 张图片（目录: %s）"
                % (ev.get("images", "?"), ev.get("dir", "?"))
            )
            self.progress_bar.setFormat("%p%")
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
        elif kind == "album_ok":
            pass  # 汇总在 all_done
        elif kind == "ingesting":
            self._album_start_text = "正在打包入库《%s》…" % ev.get("title", "")
            self.status_label.setText(self._album_start_text)
            self._log("开始打包入库：《%s》" % ev.get("title", ""))
        elif kind == "ingested":
            self.status_label.setText(
                "已入库：《%s》→ 书号 %s（metadata.opf 已同步生成）"
                % (ev.get("title", ev.get("album_id")), ev.get("book_id"))
            )
            self._log(
                "已入库：《%s》→ 书号 %s"
                % (ev.get("title", ev.get("album_id")), ev.get("book_id"))
            )
        elif kind == "skipped":
            self.status_label.setText(
                "已在书库，跳过：《%s》（书号 %s）"
                % (ev.get("title") or ev.get("album_id"), ev.get("book_id"))
            )
            self._log(
                "判重命中，跳过：《%s》（书号 %s）"
                % (ev.get("title") or ev.get("album_id"), ev.get("book_id"))
            )
        elif kind == "error":
            message = ev.get("message", "")
            self.status_label.setText("错误：%s" % message)
            self._log("错误：%s" % message)
            tb = ev.get("traceback")
            if tb:
                self._log(tb)  # bridge 的完整堆栈（排障关键）
        elif kind == "all_done":
            self.report_all_done(ev)

    def report_all_done(self, ev):
        ok = ev.get("ok") or []
        books_added = ev.get("books_added") or len(ok)
        skipped = ev.get("skipped") or []
        failed = ev.get("failed") or {}
        self.progress_bar.setVisible(False)
        task = self._active_task
        if task:
            error = failed.get(task["id"], "")
            task["state"] = ("完成" if ok else "已跳过" if skipped else
                             "已取消" if error == "已取消" else "失败")
            task["error"] = error
            self._render_task(task)
        parts = []
        if books_added:
            added_summary = "入库 %d 本" % books_added
            if ok:
                added_summary += "：" + "、".join(ok)
            parts.append(added_summary)
        if skipped:
            parts.append("跳过（已在书库）：%s" % "、".join(skipped))
        if failed:
            detail = "；".join(
                "%s: %s" % (k, v) for k, v in sorted(failed.items())
            )
            parts.append("失败 %d 个任务：%s" % (len(failed), detail))
        summary = "；".join(parts) or "无任务"
        self.status_label.setText(summary)
        self._log("全部结束：%s" % summary)
        if books_added and (task is None or task.get("db", self.gui.current_db) is self.gui.current_db):
            # legacy add_books 会同步 GUI 数据缓存，但视图仍需手动触发重载；
            # 各步骤独立容错，避免单点异常中断整条刷新链
            gui = self.gui

            def _step(func):
                try:
                    func()
                except Exception:
                    pass

            _step(lambda: gui.library_view.model().books_added(books_added))
            _step(lambda: gui.refresh_cover_browser())
            _step(lambda: gui.tags_view.recount())
        self.update_preview()

    def on_worker_finished(self):
        # UI 复位。注意：不置 self._worker = None——QThread 的 C++ 线程
        # 此刻可能尚未完全退出，解除 Python 引用会被 GC 触发析构导致闪退；
        # C++ 对象由 deleteLater 在事件循环中安全删除，Python 引用保留到
        # 下次下载覆盖。
        self.set_downloading_ui(False)
        if self._active_task and self._active_task["state"] in ("下载中", "取消中"):
            self._active_task.update(state="失败", error="下载线程未返回结果，请复制日志排查")
            self._render_task(self._active_task)
        self._start_next()

    # ---- 生命周期 ----

    def has_background_work(self):
        return (self._downloading or self._prepare_busy or self._probe is not None
                or any(slot["busy"] for slot in self._cover_slots))

    def eventFilter(self, watched, event):
        if watched is self._shutdown_parent and event.type() == QEvent.Type.Close:
            if self.has_background_work():
                self._shutdown_requested = True
                event.ignore()
                self.reject()
                return True
            self.reject()
        return super().eventFilter(watched, event)

    def closeEvent(self, event):
        event.ignore()
        self.reject()

    def reject(self):
        if not self._closing:
            self._closing = True
            self.setEnabled(False)
            self.status_label.setText("正在结束后台任务…")
            if self._downloading:
                self._worker.cancel()
            if self._prepare_busy:
                self._prepare.cancel()
            for slot in self._cover_slots:
                if slot["busy"]:
                    slot["worker"].cancel()
        # 不销毁仍在运行的 QThread；finished 信号在事件循环中处理后再关窗。
        if self.has_background_work():
            QTimer.singleShot(100, self.reject)
            return
        if self._shutdown_parent is not None:
            self._shutdown_parent.removeEventFilter(self)
        super().reject()
        if self._shutdown_requested:
            self._shutdown_requested = False
            QTimer.singleShot(0, self._shutdown_parent.close)
