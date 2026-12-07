"""离线真实 Qt 冒烟测试：calibre-debug -e tests/gui_smoke.py。

使用内存配置、模拟下载进程，不连接站点、不读写用户书库或配置。
"""
import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import sys
import types
import unittest
import tempfile
import json
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
package = types.ModuleType("calibre_plugins.jmcomic2calibre")
package.__path__ = [str(ROOT / "calibre_plugin")]
sys.modules[package.__name__] = package
from calibre_plugins.jmcomic2calibre.common import DEFAULTS
config = types.ModuleType(package.__name__ + ".config")
config.prefs = dict(DEFAULTS)
sys.modules[config.__name__] = config

from qt.core import QApplication, QDialog, QListWidgetItem, Qt
from calibre_plugins.jmcomic2calibre.dialogs import DownloadDialog, ChapterDialog
from calibre_plugins.jmcomic2calibre.worker import DownloadWorker, PrepareWorker, CoverWorker
from calibre_plugins.jmcomic2calibre.config_widget import ConfigWidget
APP = QApplication.instance() or QApplication([])


def metadata(n):
    return {"title": "测试漫画", "album_id": "123", "chapters": [
        {"id": str(100 + i), "number": i, "title": "章节 %d" % i} for i in range(1, n + 1)]}


class GuiTests(unittest.TestCase):
    def setUp(self):
        config.prefs.update(DEFAULTS)
        self.patches = [patch.object(DownloadDialog, "start_probe"),
                        patch.object(DownloadDialog, "_start_prepare"),
                        patch.object(DownloadDialog, "_start_cover_jobs"),
                        patch.object(DownloadDialog, "_start_next")]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.dialog = DownloadDialog(None, types.SimpleNamespace(gui=Mock(), version=(0, 3, 0), show_config=Mock()))
        self.dialog._python_cmd = ["python"]

    def tearDown(self):
        self.dialog._closing = True

    def test_append_during_download_and_active_duplicate_filtered(self):
        self.dialog.set_downloading_ui(True)
        self.dialog.input_edit.setPlainText("123\n456")
        self.assertTrue(self.dialog.input_edit.isEnabled())
        self.assertTrue(self.dialog.add_button.isEnabled())
        self.dialog.on_add_clicked()
        self.dialog.input_edit.setPlainText("456\n789")
        self.dialog.on_add_clicked()
        self.assertEqual(["123", "456", "789"], [t["id"] for t in self.dialog._tasks])
        self.assertEqual("", self.dialog.input_edit.toPlainText())

    def task(self, n):
        item = QListWidgetItem()
        self.dialog.queue_list.addItem(item)
        t = {"id": "123", "state": "待选择章节", "meta": metadata(n), "item": item}
        self.dialog._tasks.append(t)
        self.dialog._render_task(t)
        return t

    def prepare(self, task):
        task["state"] = "读取章节中"
        self.dialog._on_prepared({"event": "prepared", "album_id": task["id"], "meta": task["meta"]})

    def test_threshold_boundary_downloads_all_without_dialog(self):
        t = self.task(3)
        with patch.object(ChapterDialog, "exec") as execute:
            self.prepare(t)
            execute.assert_not_called()
        self.assertEqual("等待中", t["state"])
        self.assertEqual(["101", "102", "103"], t["selected"])
        self.assertEqual("123", t["ingest_meta"]["selection_key"])
        self.assertEqual("测试漫画 第1-3话", t["ingest_meta"]["title"])

    def test_only_checked_ready_tasks_are_requested(self):
        first = self.task(2)
        self.prepare(first)
        second = self.task(2)
        self.prepare(second)
        second["row"].check.setChecked(False)
        self.assertTrue(self.dialog.download_button.isEnabled())
        self.dialog.download_button.click()
        self.assertTrue(first["requested"])
        self.assertFalse(second.get("requested", False))
        first["row"].check.setChecked(False)
        self.assertFalse(first["requested"])

    def test_over_threshold_uses_dialog_and_range(self):
        t = self.task(12)
        def execute(d):
            d.range_edit.setText("1-10")
            d.apply_range()
            return QDialog.DialogCode.Accepted
        self.prepare(t)
        with patch.object(ChapterDialog, "exec", execute):
            self.dialog.edit_task(t)
        self.assertEqual(10, len(t["selected"]))
        self.assertEqual("第 1-10 集", t["label"])
        self.assertEqual("测试漫画 第1-10话", t["ingest_meta"]["title"])

    def test_cancel_edit_keeps_queued_task(self):
        t = self.task(4)
        self.prepare(t)
        with patch.object(ChapterDialog, "exec", return_value=QDialog.DialogCode.Rejected):
            self.dialog.edit_task(t)
        self.assertEqual("等待中", t["state"])
        self.assertEqual([], t["selected"])

    def test_invalid_input_disables_submission(self):
        self.dialog.input_edit.setPlainText("123\ninvalid")
        self.assertFalse(self.dialog.add_button.isEnabled())
        self.dialog.on_add_clicked()
        self.assertEqual([], self.dialog._tasks)

    def test_chapter_settings_saved_in_memory(self):
        widget = ConfigWidget()
        self.assertEqual(20, widget.chapters_per_volume.value())
        widget.auto_download_chapters.setValue(10)
        widget.chapters_per_volume.setValue(7)
        widget.save_settings()
        self.assertEqual(10, config.prefs["auto_download_chapters"])
        self.assertEqual(7, config.prefs["chapters_per_volume"])

    def test_zero_threshold_always_selects(self):
        config.prefs["auto_download_chapters"] = 0
        t = self.task(1)
        with patch.object(ChapterDialog, "exec", return_value=QDialog.DialogCode.Rejected) as execute:
            self.prepare(t)
            execute.assert_not_called()
        self.assertEqual([], t["selected"])

    def test_cover_event_uses_actual_qpixmap(self):
        from qt.core import QPixmap, QBuffer, QByteArray, QIODevice
        import base64
        t = self.task(3)
        t["state"] = "读取章节中"
        pixmap = QPixmap(20, 30)
        pixmap.fill(Qt.GlobalColor.blue)
        data = QByteArray()
        buf = QBuffer(data)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        pixmap.save(buf, "PNG")
        self.dialog._on_prepared({"event": "prepared", "album_id": "123", "meta": metadata(3),
                                 "cover": base64.b64encode(bytes(data)).decode()})
        self.assertFalse(t["cover"].isNull())
        self.assertFalse(t["row"].cover.pixmap().isNull())

    def cover_event(self, width=120, height=240):
        from qt.core import QPixmap, QBuffer, QByteArray, QIODevice
        import base64
        pixmap = QPixmap(width, height)
        pixmap.fill(Qt.GlobalColor.green)
        data = QByteArray()
        buf = QBuffer(data)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        pixmap.save(buf, "PNG")
        return {"event": "cover_ready", "album_id": "123", "cover": base64.b64encode(bytes(data)).decode()}

    def test_chapters_are_selectable_before_cover_and_cover_does_not_reset_download(self):
        task = self.task(12)
        task["state"] = "读取章节中"
        self.dialog._on_prepared({"event": "prepared", "album_id": "123", "meta": metadata(12)})
        self.assertEqual("等待中", task["state"])
        self.assertNotIn("cover", task)
        def execute(d):
            d.range_edit.setText("1-10")
            d.apply_range()
            return QDialog.DialogCode.Accepted
        with patch.object(ChapterDialog, "exec", execute):
            self.dialog.edit_task(task)
        task["state"] = "下载中"
        selected = list(task["selected"])
        self.dialog._on_cover_event(self.cover_event(), task)
        self.assertEqual("下载中", task["state"])
        self.assertEqual(selected, task["selected"])
        self.assertEqual("ready", task["cover_state"])
        # 1:2 原图缩放到 34x68，保持原比例，完整显示，不裁切或拉伸成方形。
        shown = task["row"].cover.pixmap()
        self.assertEqual((34, 68), (shown.width(), shown.height()))

    def test_late_cover_for_removed_task_does_not_touch_readded_same_id(self):
        old = self.task(4)
        old["row"].remove_button.click()
        new = self.task(4)
        self.dialog._on_cover_event(self.cover_event(), old)
        self.assertNotIn("cover", old)
        self.assertNotIn("cover", new)
        self.assertEqual(1, self.dialog.queue_list.count())

    def test_cover_failure_keeps_task_downloadable(self):
        task = self.task(2)
        self.dialog._apply_selection(task, ["101", "102"])
        self.dialog._on_cover_event({"event": "cover_error", "message": "模拟超时"}, task)
        self.assertEqual("等待中", task["state"])
        self.assertEqual("failed", task["cover_state"])

    def test_cancel_only_current_and_waits_for_finished(self):
        task = self.task(4)
        task["state"] = "下载中"
        self.dialog._active_task = task
        self.dialog._worker = Mock()
        self.dialog.set_downloading_ui(True)
        task["row"].remove_button.click()
        self.dialog._worker.cancel.assert_called_once()
        self.assertTrue(self.dialog._downloading)
        self.assertEqual([], self.dialog._tasks)
        self.assertEqual(0, self.dialog.queue_list.count())
        self.dialog.report_all_done({"failed": {"123": "已取消"}})
        self.assertEqual(0, self.dialog.queue_list.count())

    def test_cancel_waiting_tasks_keeps_current_download_running(self):
        first = self.task(4)
        second = self.task(4)
        second["id"] = "456"
        first["state"] = "下载中"
        self.dialog._apply_selection(second, ["101"])
        self.dialog._active_task = first
        self.dialog._worker = Mock()
        self.dialog.set_downloading_ui(True)
        self.dialog._render_task(second)
        self.assertTrue(second["row"].edit_button.isEnabled())
        second["row"].remove_button.click()
        self.assertEqual("已取消", second["state"])
        self.assertEqual([first], self.dialog._tasks)
        self.assertEqual("下载中", first["state"])
        self.dialog._worker.cancel.assert_not_called()

    def test_cancel_preparing_ignores_late_result_even_after_same_id_readded(self):
        old = self.task(4)
        old["state"] = "读取章节中"
        self.dialog._preparing_task = old
        self.dialog._prepare_busy = True
        self.dialog._prepare = Mock()
        old["row"].remove_button.click()
        self.dialog._prepare.cancel.assert_called_once()
        new = self.task(4)
        new["state"] = "读取章节中"
        self.dialog._on_prepared({"event": "prepared", "album_id": "123", "meta": metadata(4)})
        self.assertEqual("已取消", old["state"])
        self.assertEqual("读取章节中", new["state"])

    def test_edit_restores_selection_and_updates_range_without_auto_start(self):
        task = self.task(12)
        self.dialog._apply_selection(task, ["101", "102"])
        self.dialog._render_task(task)
        old_key = task["ingest_meta"]["selection_key"]
        def execute(d):
            self.assertEqual(["101", "102"], d.selected_ids())
            self.assertEqual("修改章节中", task["state"])
            d.range_edit.setText("3-5")
            d.apply_range()
            return QDialog.DialogCode.Accepted
        with patch.object(ChapterDialog, "exec", execute):
            task["row"].edit_button.click()
        self.assertEqual("等待中", task["state"])
        self.assertEqual(["103", "104", "105"], task["selected"])
        self.assertEqual("第 3-5 集", task["label"])
        self.assertEqual("测试漫画 第3-5话", task["ingest_meta"]["title"])
        self.assertNotEqual(old_key, task["ingest_meta"]["selection_key"])

    def test_completed_task_can_be_edited_and_submitted_again(self):
        task = self.task(8)
        self.dialog._apply_selection(task, ["101"])
        self.dialog._active_task = task
        self.dialog.report_all_done({"ok": ["123"]})
        self.assertTrue(task["row"].edit_button.isEnabled())
        with patch.object(ChapterDialog, "exec", return_value=QDialog.DialogCode.Rejected):
            task["row"].edit_button.click()
        self.assertEqual("完成", task["state"])

        def execute(dialog):
            dialog.range_edit.setText("2-3")
            dialog.apply_range()
            return QDialog.DialogCode.Accepted

        with patch.object(ChapterDialog, "exec", execute):
            task["row"].edit_button.click()
        self.assertEqual("等待中", task["state"])
        self.assertEqual(["102", "103"], task["selected"])
        self.assertTrue(self.dialog.download_button.isEnabled())
        self.dialog.download_button.click()
        self.assertTrue(task["requested"])
        self.dialog._start_next.assert_called()

    def test_dismiss_edit_keeps_old_chapters_and_active_cannot_edit(self):
        task = self.task(8)
        self.dialog._apply_selection(task, ["101"])
        self.dialog._render_task(task)
        with patch.object(ChapterDialog, "exec", return_value=QDialog.DialogCode.Rejected):
            task["row"].edit_button.click()
        self.assertEqual(["101"], task["selected"])
        self.assertEqual("等待中", task["state"])
        task["state"] = "下载中"
        self.dialog._render_task(task)
        self.assertFalse(task["row"].edit_button.isEnabled())
        with patch.object(ChapterDialog, "exec") as execute:
            task["row"].edit_button.click()
            execute.assert_not_called()

    def test_remove_completed_tasks_and_repeated_remove_are_safe(self):
        tasks = []
        for _ in range(3):
            t = self.task(4)
            t["state"] = "完成"
            tasks.append(t)
        for t in tasks:
            t["row"].remove_button.click()
            self.dialog.remove_task(t)
        self.assertEqual([], self.dialog._tasks)
        self.assertEqual(0, self.dialog.queue_list.count())
        self.dialog.gui.current_db.delete_books.assert_not_called()

    def test_main_dialog_has_only_requested_global_buttons(self):
        from qt.core import QPushButton
        labels = [b.text() for b in self.dialog.findChildren(QPushButton)]
        self.assertEqual(["添加", "复制日志", "下载勾选内容", "关闭"], labels)

    def test_progress_shows_chapter_pages_before_selected_total_is_known(self):
        self.dialog.on_worker_event({"event": "meta", "total_images": 0})
        self.assertEqual(0, self.dialog.progress_bar.maximum())
        self.dialog.on_worker_event({"event": "pages_known", "known_pages": 20,
                                    "chapters_ready": 1, "chapters_total": 2, "total": 0,
                                    "chapter_number": 3, "chapter_total": 20})
        self.dialog.on_worker_event({"event": "progress", "images": 8, "total": 0,
                                    "chapter_images": 8, "chapter_total": 20,
                                    "chapter_index": 1, "chapters_total": 2})
        self.assertEqual(20, self.dialog.progress_bar.maximum())
        self.assertEqual(8, self.dialog.progress_bar.value())
        self.assertEqual("第 3 集 · 8/20 页", self.dialog.progress_bar.text())
        self.dialog.on_worker_event({"event": "pages_known", "known_pages": 50,
                                    "chapters_ready": 2, "chapters_total": 2,
                                    "images": 20, "total": 50})
        self.assertEqual(40, self.dialog.progress_bar.value())
        self.dialog.on_worker_event({"event": "progress", "images": 25, "total": 50, "percent": 50})
        self.assertEqual(100, self.dialog.progress_bar.maximum())
        self.assertEqual(50, self.dialog.progress_bar.value())


class WorkerTests(unittest.TestCase):
    def test_prepare_returns_chapters_without_requesting_cover(self):
        import json
        worker = PrepareWorker(["123"], ["python"], None)
        received = []
        worker.message_received.connect(received.append)
        proc = Mock(returncode=0)
        proc.communicate.return_value = (json.dumps({"event": "meta", **metadata(4)}) + "\n", None)
        with tempfile.TemporaryDirectory() as tmp:
            bridge = Path(tmp) / "bridge.py"
            bridge.touch()
            worker._extract_bridge = Mock(return_value=str(bridge))
            with patch("calibre_plugins.jmcomic2calibre.worker.subprocess.Popen", return_value=proc) as popen:
                worker.run()
        cmd = popen.call_args.args[0]
        self.assertIn("--meta-only", cmd)
        self.assertNotIn("--cover-path", cmd)
        self.assertEqual("prepared", received[0]["event"])
        self.assertNotIn("cover", received[0])

    def test_cover_worker_reads_cover_independently(self):
        import base64
        worker = CoverWorker(["123"], ["python"], None)
        received = []
        worker.message_received.connect(received.append)
        def spawn(cmd, **kwargs):
            self.assertIn("--cover-only", cmd)
            self.assertNotIn("--meta-only", cmd)
            Path(cmd[cmd.index("--cover-path") + 1]).write_bytes(b"portrait image")
            proc = Mock(returncode=0)
            proc.communicate.return_value = ('{"event":"cover"}\n', None)
            return proc
        with tempfile.TemporaryDirectory() as tmp:
            bridge = Path(tmp) / "bridge.py"
            bridge.touch()
            worker._extract_bridge = Mock(return_value=str(bridge))
            with patch("calibre_plugins.jmcomic2calibre.worker.subprocess.Popen", side_effect=spawn):
                worker.run()
        self.assertEqual("cover_ready", received[0]["event"])
        self.assertEqual(b"portrait image", base64.b64decode(received[0]["cover"]))

    def test_cancel_removes_partial_folder_without_downloaded_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = DownloadWorker(["123"], ["python"], Mock())
            folder = Path(tmp) / "partial"
            folder.mkdir()
            (folder / "1.jpg").write_bytes(b"partial")
            proc = Mock(stdout=[], returncode=-15)
            proc.wait.side_effect = lambda: setattr(worker, "_cancelled", True)
            worker._work_dir = Mock(return_value=str(folder))
            with patch("calibre_plugins.jmcomic2calibre.worker.subprocess.Popen", return_value=proc):
                self.assertFalse(worker._run_one("123", "bridge.py"))
            self.assertFalse(folder.exists())
            self.assertEqual("已取消", worker.failed["123"])

    def test_prepare_failure_emits_failure_and_never_downloads(self):
        worker = PrepareWorker(["123"], ["python"], None)
        received = []
        worker.message_received.connect(received.append)
        proc = Mock(returncode=0)
        proc.communicate.return_value = ('{"event":"error","message":"模拟失败"}\n', None)
        with tempfile.TemporaryDirectory() as tmp:
            bridge = Path(tmp) / "bridge.py"
            bridge.touch()
            worker._extract_bridge = Mock(return_value=str(bridge))
            with patch("calibre_plugins.jmcomic2calibre.worker.subprocess.Popen", return_value=proc):
                worker.run()
        self.assertEqual("prepare_error", received[0]["event"])
        self.assertEqual("模拟失败", received[0]["message"])


class PipelineTests(unittest.TestCase):
    def test_real_threads_continue_queue_after_append(self):
        self._run_pipeline()

    def test_remove_active_row_waits_for_worker_then_starts_next(self):
        self._run_pipeline(remove_active=True)

    def _run_pipeline(self, remove_active=False):
        config.prefs.update(DEFAULTS)
        import threading
        import time
        started, release = threading.Event(), threading.Event()
        completed = []
        def run_one(worker, album_id, bridge_path):
            if album_id == "123":
                started.set()
                release.wait(3)
            if worker._cancelled:
                worker.failed[album_id] = "已取消"
                return False
            worker.ok_ids.append(album_id)
            completed.append(album_id)
        with tempfile.TemporaryDirectory() as tmp:
            def bridge(worker):
                path = Path(tmp) / (worker.album_ids[0] + ".py")
                path.touch()
                return str(path)
            with patch.object(DownloadDialog, "start_probe"), patch.object(DownloadDialog, "_start_prepare"), patch.object(DownloadDialog, "_start_cover_jobs"), patch.object(DownloadWorker, "_extract_bridge", bridge), patch.object(DownloadWorker, "_run_one", run_one):
                dialog = DownloadDialog(None, types.SimpleNamespace(gui=Mock(), version=(0, 3, 0), show_config=Mock()))
                dialog._python_cmd = ["python"]
                try:
                    for album_id in ("123", "456"):
                        dialog.input_edit.setPlainText(album_id)
                        dialog.on_add_clicked()
                        task = dialog._tasks[-1]
                        task["state"] = "读取章节中"
                        meta = metadata(2)
                        meta["album_id"] = album_id
                        dialog._on_prepared({"event": "prepared", "album_id": album_id, "meta": meta})
                        dialog.on_download_clicked()
                        if album_id == "123":
                            self.assertTrue(started.wait(2))
                            self.assertTrue(dialog._downloading)
                    self.assertEqual("等待中", dialog._tasks[1]["state"])
                    if remove_active:
                        dialog._tasks[0]["row"].remove_button.click()
                        self.assertTrue(dialog._downloading)
                        self.assertEqual(1, dialog.queue_list.count())
                        self.assertEqual(["456"], [t["id"] for t in dialog._tasks])
                    release.set()
                    deadline = time.monotonic() + 3
                    expected = ["456"] if remove_active else ["123", "456"]
                    while time.monotonic() < deadline and (dialog._downloading or len(completed) < len(expected)):
                        APP.processEvents()
                        time.sleep(0.005)
                    self.assertEqual(expected, completed)
                    self.assertEqual(["完成"] * len(expected), [t["state"] for t in dialog._tasks])
                finally:
                    release.set()
                    dialog._closing = True
                    if dialog._downloading:
                        dialog._worker.wait(3000)
                    APP.processEvents()


class IngestTests(unittest.TestCase):
    def test_default_volumes_package_only_their_chapters_and_retry_skips_existing_volume(self):
        chapters = [{"id": str(1000 - number), "number": number} for number in range(1, 46)]
        meta = {"event": "meta", "title": "示例", "chapters": chapters}
        selection = {"selected": [chapter["id"] for chapter in chapters]}
        db = Mock()
        entries = {}
        db.new_api.search.side_effect = lambda query: set(entries)
        db.new_api.get_metadata.side_effect = entries.__getitem__
        archives = []
        failed_once = False

        def add_book(paths, formats, metadata, return_ids):
            nonlocal failed_once
            book = metadata[0]
            if book.title == "示例 第21-40话" and not failed_once:
                failed_once = True
                return []
            path = Path(paths[0])
            with zipfile.ZipFile(path) as archive:
                self.assertIn(f"<Title>{book.title}</Title>", archive.read("ComicInfo.xml").decode())
                numbers = [int(name.split("_")[0]) for name in archive.namelist()[1:]]
            self.assertEqual(book.title + ".cbz", path.name)
            archives.append((book.title, numbers))
            book_id = len(entries) + 1
            entries[book_id] = book
            return [book_id]

        db.add_books.side_effect = add_book
        with tempfile.TemporaryDirectory() as folder, patch.dict(config.prefs, DEFAULTS):
            config.prefs["keep_workdir"] = True
            for chapter in reversed(chapters):
                (Path(folder) / f"{chapter['number']:05d}_00001.jpg").write_bytes(b"image")

            def run_worker():
                worker = DownloadWorker(["123"], ["python"], db, selection=selection)
                worker._work_dir = Mock(return_value=folder)
                proc = Mock(returncode=0, stdout=[
                    json.dumps(meta), json.dumps({"event": "downloaded", "dir": folder, "images": 45}),
                ])
                with patch("calibre_plugins.jmcomic2calibre.worker.subprocess.Popen", return_value=proc):
                    result = worker._run_one("123", "bridge.py")
                return result, worker

            result, worker = run_worker()
            self.assertFalse(result)
            self.assertEqual(1, worker.books_added)
            self.assertIn("第21-40话", worker.failed["123"])
            result, worker = run_worker()
            self.assertTrue(result)
            self.assertEqual(2, worker.books_added)
            self.assertEqual(["123"], worker.ok_ids)

            sparse = [chapters[index]["id"] for index in (0, 2, 8)]
            volumes = worker._volume_inputs("123", folder, meta, sparse, 2)
            self.assertEqual(["示例 第1、3话", "示例 第9话"], [entry["title"] for entry, _ in volumes])
            self.assertEqual([(meta, None)], worker._volume_inputs("123", folder, meta, sparse, 0))

        self.assertEqual([
            ("示例 第1-20话", list(range(1, 21))),
            ("示例 第21-40话", list(range(21, 41))),
            ("示例 第41-45话", list(range(41, 46))),
        ], archives)
        identifiers = [book.get_identifiers() for book in entries.values()]
        self.assertEqual({"123"}, {entry["jmcomic"] for entry in identifiers})
        self.assertEqual(3, len({entry["jmchapters"] for entry in identifiers}))

    def test_partial_selection_does_not_block_other_selection_or_full_album(self):
        from calibre_plugins.jmcomic2calibre.ingest import create_book
        from calibre.ebooks.metadata.book.base import Metadata
        db = Mock()
        db.new_api.search.return_value = {1}
        old = Metadata("已下载选集")
        old.set_identifiers({"jmcomic": "123", "jmchapters": "123-sfirst"})
        db.new_api.get_metadata.return_value = old
        db.add_books.return_value = [2]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "1.jpg").write_bytes(b"image")
            result = create_book("123", tmp, {"title": "鬼畜英雄 第1-10话", "selection_key": "123-ssecond"}, db)
            self.assertEqual("ingested", result["status"])
            cbz = Path(db.add_books.call_args.args[0][0])
            self.assertEqual("鬼畜英雄 第1-10话.cbz", cbz.name)
            self.assertEqual("鬼畜英雄 第1-10话", db.add_books.call_args.args[2][0].title)
            with zipfile.ZipFile(cbz) as archive:
                self.assertIn("<Title>鬼畜英雄 第1-10话</Title>", archive.read("ComicInfo.xml").decode("utf-8"))
            identifiers = db.add_books.call_args.args[2][0].get_identifiers()
            self.assertEqual("123", identifiers["jmcomic"])
            self.assertEqual("123-ssecond", identifiers["jmchapters"])
            self.assertTrue(identifiers["url"].endswith("/album/123/"))
            result = create_book("123", tmp, {"title": "全本"}, db)
            self.assertEqual("ingested", result["status"])
            self.assertNotIn("jmchapters", db.add_books.call_args.args[2][0].get_identifiers())
            result = create_book("123", tmp, {"selection_key": "123-sfirst"}, db)
            self.assertEqual("skipped", result["status"])
            old.set_identifiers({"jmcomic": "123"})
            result = create_book("123", tmp, {"selection_key": "123-ssecond"}, db)
            self.assertEqual("skipped", result["status"])


class CoverPipelineTests(unittest.TestCase):
    def test_slow_cover_threads_do_not_block_chapter_selection_or_downloads(self):
        import threading
        import time
        config.prefs.update(DEFAULTS)
        gate = threading.Event()
        both_started = threading.Event()
        lock = threading.Lock()
        started, downloads = [], []
        cover_event = GuiTests.cover_event(self)
        def cover_run(worker):
            with lock:
                started.append(worker.album_ids[0])
                if len(started) == 2:
                    both_started.set()
            gate.wait(3)
            if not worker._cancelled:
                worker.message_received.emit({**cover_event, "album_id": worker.album_ids[0]})
        def download(worker, album_id, bridge_path):
            downloads.append(album_id)
            worker.ok_ids.append(album_id)
        with tempfile.TemporaryDirectory() as tmp:
            def bridge(worker):
                path = Path(tmp) / (worker.album_ids[0] + ".py")
                path.touch()
                return str(path)
            with patch.object(DownloadDialog, "start_probe"), patch.object(DownloadDialog, "_start_prepare"), patch.object(CoverWorker, "run", cover_run), patch.object(DownloadWorker, "_run_one", download), patch.object(DownloadWorker, "_extract_bridge", bridge):
                d = DownloadDialog(None, types.SimpleNamespace(gui=Mock(), version=(0, 3, 4)))
                d._python_cmd = ["python"]
                try:
                    for album_id in ("123", "456"):
                        d.input_edit.setPlainText(album_id)
                        d.on_add_clicked()
                        task = d._tasks[-1]
                        task["state"] = "读取章节中"
                        meta = metadata(2)
                        meta["album_id"] = album_id
                        d._on_prepared({"event": "prepared", "album_id": album_id, "meta": meta})
                        d.on_download_clicked()
                    self.assertTrue(both_started.wait(2))
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and (len(downloads) < 2 or d._downloading):
                        APP.processEvents()
                        time.sleep(0.005)
                    self.assertEqual(["123", "456"], downloads)
                    self.assertTrue(all(t["cover_state"] == "loading" for t in d._tasks))
                    gate.set()
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and any(s["busy"] for s in d._cover_slots):
                        APP.processEvents()
                        time.sleep(0.005)
                    self.assertTrue(all(t["cover_state"] == "ready" for t in d._tasks))
                    self.assertEqual(["完成", "完成"], [t["state"] for t in d._tasks])
                finally:
                    gate.set()
                    d._closing = True
                    for slot in d._cover_slots:
                        if slot["busy"]:
                            slot["worker"].wait(3000)
                    if d._downloading:
                        d._worker.wait(3000)
                    APP.processEvents()


class BackgroundWindowTests(unittest.TestCase):
    def setUp(self):
        from qt.core import QWidget
        self.main = QWidget()
        self.main.current_db = Mock()
        self.plugin = types.SimpleNamespace(gui=self.main, version=(0, 3, 6))
        self.probe = patch.object(DownloadDialog, "start_probe")
        self.probe.start()
        self.addCleanup(self.probe.stop)

    def tearDown(self):
        d = getattr(self.plugin, "_download_dialog", None)
        if d is not None:
            d._downloading = False
            d._prepare_busy = False
            d._probe = None
            for slot in d._cover_slots:
                slot["busy"] = False
            d.reject()
        self.main.close()
        APP.processEvents()

    def show_download(self):
        from calibre_plugins.jmcomic2calibre.ui import InterfacePlugin
        InterfacePlugin.show_dialog(self.plugin)
        return self.plugin._download_dialog

    def test_nonmodal_window_minimizes_and_reopens_same_queue(self):
        d = self.show_download()
        self.assertIsNone(d.parent())
        self.assertEqual(Qt.WindowModality.NonModal, d.windowModality())
        self.assertTrue(d.windowFlags() & Qt.WindowType.WindowMinimizeButtonHint)
        d.input_edit.setPlainText("123")
        d._python_cmd = ["python"]
        with patch.object(d, "_start_prepare"):
            d.on_add_clicked()
        d.showMinimized()
        APP.processEvents()
        self.assertTrue(d.isMinimized())
        self.assertIs(d, self.show_download())
        self.assertFalse(d.isMinimized())
        self.assertEqual(["123"], [t["id"] for t in d._tasks])
        original_db = self.main.current_db
        self.main.current_db = Mock()
        self.assertIs(original_db, d._tasks[0]["db"])
        self.assertIsNone(APP.activeModalWidget())
        chapter = ChapterDialog(d, metadata(4))
        self.assertEqual(Qt.WindowModality.WindowModal, chapter.windowModality())
        self.assertIs(d, chapter.parent())

    def test_closed_window_can_open_fresh_session(self):
        d = self.show_download()
        d.reject()
        fresh = self.show_download()
        self.assertIsNot(d, fresh)
        self.assertFalse(fresh._closing)

    def test_main_close_waits_for_background_worker_then_closes(self):
        import time
        d = self.show_download()
        self.main.show()
        d._worker = Mock()
        d._downloading = True
        self.main.close()
        self.assertTrue(d._shutdown_requested)
        self.assertTrue(self.main.isVisible())
        d._worker.cancel.assert_called_once()
        d._downloading = False
        deadline = time.monotonic() + 1
        while self.main.isVisible() and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(0.01)
        self.assertFalse(self.main.isVisible())
        self.assertFalse(d.isVisible())


suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(cls)
                           for cls in (GuiTests, WorkerTests, PipelineTests, IngestTests, CoverPipelineTests, BackgroundWindowTests))
result = unittest.TextTestRunner(verbosity=2).run(suite)
if not result.wasSuccessful():
    raise SystemExit(1)
