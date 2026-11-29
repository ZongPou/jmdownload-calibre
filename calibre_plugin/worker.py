"""下载工作线程：提取 bridge.py → 子进程执行 → JSON 事件流转发到 UI。

由系统 Python（doctor 探测到的解释器）运行 bridge，本线程只做进程
管理与事件转发，不做下载。取消 = 终止当前子进程并停止后续队列。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import traceback
import tempfile
import base64

from qt.core import QThread, pyqtSignal

from calibre_plugins.jmcomic2calibre.common import download_title, parse_event_line, selection_key
from calibre_plugins.jmcomic2calibre.config import prefs
from calibre_plugins.jmcomic2calibre.packaging import collect_images

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class DownloadWorker(QThread):
    """album_ids 队列逐个下载；event 信号把事件 dict 发回 UI 线程。

    下载成功后在本线程内完成打包入库（ingest.create_book）。
    """

    message_received = pyqtSignal(object)

    def __init__(
        self, album_ids: list[str], python_cmd: list[str], db, parent=None,
        selection=None,
    ):
        super().__init__(parent)
        self.album_ids = list(album_ids)
        self.python_cmd = list(python_cmd)
        self.db = db
        self._proc: subprocess.Popen | None = None
        self._cancelled = False
        self._meta: dict[str, dict] = {}
        self.ok_ids: list[str] = []
        self.skipped_ids: list[str] = []
        self.failed: dict[str, str] = {}
        self.books_added = 0
        self.selection = selection or {}

    # ---- 对外：取消 ----

    def cancel(self):
        self._cancelled = True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    # ---- 内部 ----

    def _extract_bridge(self) -> str:
        data = get_resources("bridge.py")  # noqa: F821 插件系统注入
        if not data:
            raise RuntimeError("插件包内找不到 bridge.py")
        fd, path = tempfile.mkstemp(prefix="jm2calibre_bridge_", suffix=".py")
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return path

    def _work_dir(self, album_id: str) -> str:
        base = prefs["work_dir"] or os.path.join(
            tempfile.gettempdir(), "jmcomic2calibre"
        )
        os.makedirs(base, exist_ok=True)
        return tempfile.mkdtemp(prefix=album_id + "_", dir=base)

    def _volume_inputs(self, album_id, folder, meta, selected, per_volume):
        ingest_meta = self.selection.get("ingest_meta", {})
        if not per_volume or len(selected) <= per_volume:
            return [({**meta, **ingest_meta}, None)]

        chapters = meta["chapters"]
        selected_ids = set(selected)
        chosen = [chapter for chapter in chapters if chapter["id"] in selected_ids]
        if len(chosen) != len(selected_ids):
            raise ValueError("分卷时找不到已选章节")

        images_by_chapter = {f"{chapter['number']:05d}": [] for chapter in chosen}
        for path in collect_images(folder):
            prefix, separator, _ = os.path.basename(path).partition("_")
            if separator and prefix in images_by_chapter:
                images_by_chapter[prefix].append(path)
        for chapter in chosen:
            if not images_by_chapter[f"{chapter['number']:05d}"]:
                raise ValueError(f"第 {chapter['number']} 集没有可打包的图片")

        volumes = []
        for start in range(0, len(chosen), per_volume):
            volume = chosen[start:start + per_volume]
            ids = [chapter["id"] for chapter in volume]
            numbers = [chapter["number"] for chapter in volume]
            volume_meta = {
                **meta,
                "title": download_title(str(meta.get("title") or album_id), numbers, album_id),
                "selection_key": selection_key(album_id, chapters, ids),
            }
            images = [path for number in numbers for path in images_by_chapter[f"{number:05d}"]]
            volumes.append((volume_meta, images))
        return volumes

    def _run_one(self, album_id: str, bridge_path: str) -> bool:
        out_dir = self._work_dir(album_id)
        self._current_out_dir = out_dir
        keep = bool(prefs["keep_workdir"])
        per_volume = max(0, int(prefs["chapters_per_volume"]))
        cmd = list(self.python_cmd) + [
            bridge_path,
            "--album-id",
            album_id,
            "--out-dir",
            out_dir,
        ]
        proxy = prefs["proxy"]
        selected = self.selection.get("selected") or []
        if selected:
            cmd += ["--chapters", ",".join(selected)]
        snapshot = self.selection.get("meta", {}).get("album_snapshot")
        if snapshot:
            cache_path = os.path.join(out_dir, "album.json")
            with open(cache_path, "w", encoding="utf-8") as handle:
                json.dump(snapshot, handle, ensure_ascii=False)
            cmd += ["--album-cache", cache_path]
        if proxy:
            cmd += ["--proxy", proxy]

        self.message_received.emit({"event": "album_start", "album_id": album_id})
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_CREATE_NO_WINDOW,
            )
            if self._cancelled:
                self._proc.terminate()
        except OSError as exc:
            self.failed[album_id] = f"无法启动解释器: {exc}"
            return False

        downloaded_dir = None
        error_message = None
        log_tail: list[str] = []  # 失败诊断：保留 jmcomic 输出最后几行
        proc = self._proc
        for line in proc.stdout:  # type: ignore[union-attr]
            ev = parse_event_line(line)
            if ev is None:
                continue
            if ev["event"] == "meta":
                self._meta[album_id] = {
                    k: v for k, v in ev.items() if k not in ("event", "album_id")
                }
            elif ev["event"] == "downloaded":
                downloaded_dir = ev.get("dir")
            elif ev["event"] == "error":
                error_message = ev.get("message", "未知错误")
            elif ev["event"] == "log":
                log_tail.append(ev.get("message", ""))
                if len(log_tail) > 30:
                    del log_tail[:-30]
            ev["album_id"] = album_id
            self.message_received.emit(ev)

        proc.wait()
        returncode = proc.returncode
        self._proc = None  # 进程已结束，取消不再需要引用；退出码已保存

        if self._cancelled:
            if not keep and os.path.isdir(out_dir):
                shutil.rmtree(out_dir, ignore_errors=True)
            self.failed[album_id] = "已取消"
            return False
        def fail_with_log(message: str) -> str:
            tail = [s for s in log_tail if s.strip()][-3:]
            return message + (
                "（日志尾部: " + " / ".join(tail) + "）" if tail else ""
            )

        if error_message is not None:
            self.failed[album_id] = fail_with_log(error_message)
            if not keep and os.path.isdir(out_dir):
                shutil.rmtree(out_dir, ignore_errors=True)
            return False
        if returncode != 0:
            self.failed[album_id] = fail_with_log(
                f"bridge 异常退出（码 {returncode}）"
            )
            return False

        # ---- 阶段 3：打包入库 ----
        folder = downloaded_dir or out_dir
        initial_count = self.books_added
        try:
            from calibre_plugins.jmcomic2calibre.ingest import create_book

            volumes = self._volume_inputs(
                album_id, folder, self._meta.get(album_id, {}), selected, per_volume
            )
            if len(volumes) > 1:
                self.message_received.emit({
                    "event": "log", "message": f"已选 {len(selected)} 集，分为 {len(volumes)} 卷打包",
                })
            for meta, images in volumes:
                if self._cancelled:
                    self.failed[album_id] = "已取消"
                    return False
                title = str(meta.get("title") or album_id)
                self.message_received.emit({"event": "ingesting", "album_id": album_id, "title": title})
                outcome = create_book(album_id, folder, meta, self.db, prefs["web_domain"], images=images)
                status = outcome["status"]
                if status == "failed":
                    raise RuntimeError(f"《{title}》：{outcome.get('message') or '入库失败'}")
                self.books_added += int(status == "ingested")
                self.message_received.emit({"event": status, "album_id": album_id, **outcome})
        except Exception as exc:
            self.message_received.emit({
                "event": "log",
                "message": "入库失败堆栈:\n" + traceback.format_exc(),
            })
            self.failed[album_id] = f"入库失败: {exc}"
            return False

        completed = self.ok_ids if self.books_added > initial_count else self.skipped_ids
        completed.append(album_id)
        if not keep and os.path.isdir(out_dir):
            shutil.rmtree(out_dir, ignore_errors=True)
        return True

    def run(self):
        bridge_path = None
        try:
            bridge_path = self._extract_bridge()
        except Exception as exc:
            self.message_received.emit({"event": "error", "message": str(exc)})
            self.message_received.emit({"event": "all_done"})
            return
        try:
            for album_id in self.album_ids:
                if self._cancelled:
                    break
                try:
                    self._run_one(album_id, bridge_path)
                except Exception as exc:
                    self.failed[album_id] = str(exc)
                    self.message_received.emit({"event": "error", "album_id": album_id,
                                                "message": str(exc), "traceback": traceback.format_exc()})
                finally:
                    if not prefs["keep_workdir"] and getattr(self, "_current_out_dir", None):
                        shutil.rmtree(self._current_out_dir, ignore_errors=True)
        finally:
            if bridge_path:
                try:
                    os.unlink(bridge_path)
                except OSError:
                    pass
        self.message_received.emit(
            {
                "event": "all_done",
                "ok": self.ok_ids,
                "books_added": self.books_added,
                "skipped": self.skipped_ids,
                "failed": dict(self.failed),
            }
        )


class PrepareWorker(DownloadWorker):
    """仅预读章节；封面由 CoverWorker 独立加载。"""

    def run(self):
        bridge_path = None
        try:
            bridge_path = self._extract_bridge()
            with tempfile.TemporaryDirectory(prefix="jm_preview_") as tmp:
                for album_id in self.album_ids:
                    if self._cancelled:
                        break
                    cmd = self.python_cmd + [bridge_path, "--album-id", album_id,
                        "--out-dir", tmp, "--meta-only"]
                    if prefs["proxy"]:
                        cmd += ["--proxy", prefs["proxy"]]
                    try:
                        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace", creationflags=_CREATE_NO_WINDOW)
                        if self._cancelled:
                            self._proc.terminate()
                        output, _ = self._proc.communicate(timeout=120)
                        meta, error = None, None
                        for line in output.splitlines():
                            ev = parse_event_line(line)
                            if not ev:
                                continue
                            if ev["event"] == "meta":
                                meta = ev
                            elif ev["event"] == "error":
                                error = ev.get("message", "读取章节失败")
                            elif ev["event"] == "log":
                                self.message_received.emit(ev)
                        if error or not meta or self._proc.returncode:
                            raise RuntimeError(error or "无法获取章节列表")
                        if not self._cancelled:
                            self.message_received.emit({"event": "prepared", "album_id": album_id,
                                                        "meta": meta})
                    except Exception as exc:
                        if self._proc is not None and self._proc.poll() is None:
                            self._proc.kill()
                            self._proc.communicate()
                        if not self._cancelled:
                            self.message_received.emit({"event": "prepare_error", "album_id": album_id,
                                                        "message": str(exc)})
                    finally:
                        self._proc = None
        except Exception as exc:
            for album_id in self.album_ids:
                self.message_received.emit({"event": "prepare_error", "album_id": album_id,
                                            "message": str(exc)})
        finally:
            if bridge_path:
                try:
                    os.unlink(bridge_path)
                except OSError:
                    pass


class CoverWorker(DownloadWorker):
    """封面独立进程：不获取漫画详情，失败不影响章节与下载。"""

    def run(self):
        bridge_path = None
        album_id = self.album_ids[0]
        try:
            bridge_path = self._extract_bridge()
            with tempfile.TemporaryDirectory(prefix="jm_cover_") as tmp:
                cover_path = os.path.join(tmp, "cover.jpg")
                cmd = self.python_cmd + [bridge_path, "--album-id", album_id,
                    "--out-dir", tmp, "--cover-only", "--cover-path", cover_path]
                if prefs["proxy"]:
                    cmd += ["--proxy", prefs["proxy"]]
                self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                    errors="replace", creationflags=_CREATE_NO_WINDOW)
                if self._cancelled:
                    self._proc.terminate()
                try:
                    output, _ = self._proc.communicate(timeout=60)
                finally:
                    # 先结束占用封面文件的进程，再让 TemporaryDirectory 清理。
                    if self._proc.poll() is None:
                        self._proc.kill()
                        self._proc.communicate()
                error, ready = None, False
                for line in output.splitlines():
                    ev = parse_event_line(line)
                    if not ev:
                        continue
                    if ev["event"] == "cover":
                        ready = True
                    elif ev["event"] == "error":
                        error = ev.get("message", "封面获取失败")
                if self._cancelled:
                    return
                if error or self._proc.returncode or not ready:
                    raise RuntimeError(error or "未返回封面")
                with open(cover_path, "rb") as handle:
                    data = base64.b64encode(handle.read()).decode("ascii")
                self.message_received.emit({"event": "cover_ready", "album_id": album_id, "cover": data})
        except Exception as exc:
            if self._proc is not None and self._proc.poll() is None:
                self._proc.kill()
                self._proc.communicate()
            if not self._cancelled:
                self.message_received.emit({"event": "cover_error", "album_id": album_id, "message": str(exc)})
        finally:
            self._proc = None
            if bridge_path:
                try:
                    os.unlink(bridge_path)
                except OSError:
                    pass
