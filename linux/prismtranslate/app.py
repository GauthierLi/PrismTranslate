"""Application lifecycle, user actions and single-instance IPC."""

import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import uuid

from PySide6.QtCore import QObject, QPoint, QLockFile, QRunnable, QThreadPool, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QActionGroup, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QSystemTrayIcon

from .core import LANGUAGES, MODES, Settings, UserError, config_path, list_models, translate
from .capture import crop_screens
from .desktop import (CaptureCancelled, X11Hotkey, X11PointerMonitor, activate_window,
                      capture_wayland, recognize, system_reduce_motion, x11_compositing_active)
from .floating import FloatingBall
from .language import detector, is_already
from .pet import SKINS
from .views import RegionSelector, SettingsWindow, Subtitle, apply_theme


class JobSignals(QObject):
    finished = Signal(str, object, object)


class Job(QRunnable):
    def __init__(self, function):
        super().__init__()
        self.identifier = uuid.uuid4().hex
        self.function = function
        self.signals = JobSignals()

    def run(self):
        try:
            result = self.function()
            self.signals.finished.emit(self.identifier, result, None)
        except Exception as exc:
            error = exc if isinstance(exc, UserError) else UserError("操作失败，请检查服务和配置后重试。")
            self.signals.finished.emit(self.identifier, None, error)


class Controller(QObject):
    def __init__(self, app, settings, server):
        super().__init__()
        self.app, self.settings, self.server = app, settings, server
        self.wayland = (os.environ.get("XDG_SESSION_TYPE") == "wayland" or
                        app.platformName().startswith("wayland"))
        self.pool = QThreadPool(self)
        # Translations run in parallel; screen OCR is exclusive (ocr_busy).
        self.pool.setMaxThreadCount(4)
        self.jobs = {}
        self.ocr_busy = False
        # The latest request owns the subtitle; older results are dropped.
        self.presented = 0
        self.deferred = None
        self.quitting = False
        self.selectors = []
        self.selection_active = False
        self.capture_restore = []
        self.capturing = False
        self.icon = QIcon(str(Path(__file__).parent / "logo.png"))
        if self.icon.isNull():
            self.icon = QIcon(str(Path(__file__).resolve().parents[2] / "Resources/logo.png"))
        app.setWindowIcon(self.icon)
        self.window = SettingsWindow(settings)
        self.subtitle = Subtitle(settings)
        self.ball = FloatingBall(settings, self.icon)
        self.menu = QMenu()
        self.menu.addAction("翻译剪贴板 · Ctrl+Shift+T", self.translate_clipboard)
        self.menu.addAction("截图识别 (OCR)", lambda: self.capture(False))
        self.menu.addAction("截图识别并翻译", lambda: self.capture(True))
        self.menu.addAction("从图片识别… · Ctrl+O", self.open_image)
        self.menu.addSeparator()
        self.choice_groups = []
        self.mode_menu = self.add_choices("快捷键功能 (Ctrl+Shift+T)", MODES,
                                          lambda: self.settings.mode, self.change_mode)
        self.language_menu = self.add_choices("目标语言", dict(LANGUAGES),
                                              lambda: self.settings.target, self.change_target)
        self.watch_action = self.menu.addAction("自动监听粘贴板", self.toggle_watch)
        self.watch_action.setCheckable(True)
        self.ball_action = self.menu.addAction("显示悬浮球", self.toggle_ball)
        self.ball_action.setCheckable(True)
        self.skin_menu = self.add_choices("宠物皮肤", SKINS, lambda: self.settings.ball_skin, self.change_skin)
        self.menu.addSeparator()
        self.menu.addAction("设置…", self.show_settings)
        self.menu.addAction("截图权限…", self.show_capture_help)
        self.menu.addAction("退出棱镜翻译 · Ctrl+Q", self.quit)
        self.menu.aboutToShow.connect(self.sync_menu)
        # Ball menu: the same items and order as AppDelegate.buildBallMenu.
        self.ball_menu = QMenu()
        self.ball_tasks = [self.ball_menu.addAction(title, callback) for title, callback in (
            ("翻译剪贴板内容", self.translate_clipboard),
            ("截图识别 (OCR)", lambda: self.capture(False)),
            ("截图识别并翻译 (OCR翻译)", lambda: self.capture(True)))]
        self.ball_titles = [action.text() for action in self.ball_tasks]
        self.add_choices("快捷键功能 (Ctrl+Shift+T)", MODES, lambda: self.settings.mode,
                         self.change_mode, self.ball_menu)
        self.ball_menu.addSeparator()
        self.ball_watch_action = self.ball_menu.addAction("自动监听粘贴板", self.toggle_watch)
        self.ball_watch_action.setCheckable(True)
        self.ball_menu.addSeparator()
        self.add_choices("宠物皮肤", SKINS, lambda: self.settings.ball_skin, self.change_skin, self.ball_menu)
        self.ball_menu.addAction("隐藏悬浮球", self.toggle_ball)
        self.ball_menu.addSeparator()
        self.ball_menu.addAction("长按悬浮球可快速选择").setEnabled(False)
        self.ball_menu.aboutToShow.connect(self.sync_menu)
        self.open_shortcut = QShortcut(QKeySequence("Ctrl+O"), self.window)
        self.open_shortcut.activated.connect(self.open_image)
        self.quit_shortcut = QShortcut(QKeySequence("Ctrl+Q"), self.window)
        self.quit_shortcut.activated.connect(self.quit)
        self.tray = QSystemTrayIcon(self.icon, self)
        self.tray.setToolTip("棱镜翻译")
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.tray_clicked)
        has_tray = QSystemTrayIcon.isSystemTrayAvailable()
        app.setProperty("has_tray", has_tray)
        if has_tray:
            self.tray.show()
        self.ball.menu_requested.connect(self.ball_menu.popup)
        self.ball.quick_action.connect(self.quick_action)
        self.window.save_requested.connect(self.save)
        self.window.translate_requested.connect(self.translate_text)
        self.window.clipboard_requested.connect(self.translate_clipboard)
        self.window.capture_requested.connect(self.capture)
        self.window.models_requested.connect(self.refresh_models)
        self.window.permissions_requested.connect(self.show_capture_help)
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(300)
        self.save_timer.timeout.connect(self.save)
        self.window.changed.connect(self.settings_changed)
        self.ball.moved.connect(self.save_positions)
        self.subtitle.moved.connect(self.save_positions)
        QApplication.clipboard().dataChanged.connect(self.clipboard_changed)
        self.hotkey = None
        self.pointer_monitor = None
        if sys.platform == "linux" and app.platformName() == "xcb" and not self.wayland:
            try:
                self.pointer_monitor = X11PointerMonitor(self)
                self.pointer_monitor.clicked.connect(self.subtitle.dismiss_outside)
                self.subtitle.visibility_changed.connect(self.pointer_monitor.set_active)
            except UserError as exc:
                self.window.status.setText(str(exc))
            try:
                self.hotkey = X11Hotkey(self)
                self.hotkey.activated.connect(lambda: self.action(self.settings.mode))
            except UserError as exc:
                self.window.status.setText(str(exc))
        elif self.wayland:
            self.window.status.setText("Wayland：请在系统设置绑定全局快捷键；截图使用系统授权对话框。")
        self.menu.actions()[0].setText("翻译剪贴板" + (" · Ctrl+Shift+T" if self.hotkey else ""))
        if settings.show_ball:
            self.ball.show()
        self.server.newConnection.connect(self.accept_connection)
        self.app.aboutToQuit.connect(self.cleanup)
        # Like macOS, start in the tray/ball. Without either, settings is the
        # only way back into the app.
        if not has_tray and not settings.show_ball:
            self.window.show()
        # Load language profiles now; clipboard checks run on the UI thread.
        threading.Thread(target=detector, daemon=True).start()
        if settings.provider == "ollama":
            self.refresh_models()
        self.app.applicationStateChanged.connect(self.application_state_changed)
        self.app.screenAdded.connect(self.screen_added)
        self.app.screenRemoved.connect(self.capture_screen_changed)
        self.app.primaryScreenChanged.connect(self.capture_screen_changed)
        for screen in self.app.screens():
            self.watch_screen(screen)

    def watch_screen(self, screen):
        screen.geometryChanged.connect(self.capture_screen_changed)
        screen.logicalDotsPerInchChanged.connect(self.capture_screen_changed)
        screen.physicalDotsPerInchChanged.connect(self.capture_screen_changed)

    def screen_added(self, screen):
        self.watch_screen(screen)
        self.capture_screen_changed()

    def capture_screen_changed(self, *_):
        if self.selectors and not self.quitting:
            self.cancel_capture()

    def application_state_changed(self, state):
        if not self.selectors or self.quitting:
            return
        if state == Qt.ApplicationState.ApplicationActive:
            self.selection_active = True
        elif self.selection_active:
            self.cancel_capture()

    def add_choices(self, title, choices, current, callback, parent=None):
        menu = (parent or self.menu).addMenu(title)
        group = QActionGroup(menu)
        group.setExclusive(True)
        for key, name in choices.items():
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setData(key)
            action.setChecked(key == current())
            action.triggered.connect(lambda checked=False, key=key: callback(key))
            group.addAction(action)
        self.choice_groups.append((group, current))
        return menu

    def sync_menu(self):
        for group, current in self.choice_groups:
            for action in group.actions():
                action.setChecked(action.data() == current())
        self.watch_action.setChecked(self.settings.watch_clipboard)
        self.ball_watch_action.setChecked(self.settings.watch_clipboard)
        self.ball_action.setChecked(self.settings.show_ball)
        for action, mode, title in zip(self.menu.actions()[:3], MODES,
                                       ("翻译剪贴板", "截图识别 (OCR)", "截图识别并翻译")):
            action.setText(title + (" · Ctrl+Shift+T" if self.hotkey and mode == self.settings.mode else ""))
        for action, mode, title in zip(self.ball_tasks, MODES, self.ball_titles):
            action.setText(title + ("\tCtrl+Shift+T" if self.hotkey and mode == self.settings.mode else ""))

    def change_mode(self, mode):
        self.window.mode.setCurrentIndex(self.window.mode.findData(mode))
        self.save()

    def change_target(self, target):
        self.window.target.setCurrentIndex(self.window.target.findData(target))
        self.save()

    def change_skin(self, skin):
        self.window.skin.setCurrentIndex(self.window.skin.findData(skin))
        self.save()

    def toggle_watch(self):
        self.window.watch.setChecked(not self.window.watch.isChecked())
        self.save()

    def toggle_ball(self):
        if not self.app.property("has_tray") and not self.window.isVisible() and self.window.ball.isChecked():
            self.show_settings()
        self.window.ball.setChecked(not self.window.ball.isChecked())
        self.save()

    def save_positions(self):
        try:
            self.settings.save()
        except UserError as exc:
            self.show_error(exc)

    def show_settings(self):
        if self.window.isMinimized():
            self.window.showNormal()
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        # An IPC request carries no input event, so Qt's timestamp above can
        # lose to the app the user is typing in. Repeat it with server time.
        activate_window(self.window)

    def show_capture_help(self):
        QMessageBox.information(self.window, "截图权限",
                                "Wayland 截图由桌面的系统授权界面处理。请确认已安装并启用当前桌面的截屏服务。"
                                if self.wayland else
                                "当前 X11 会话可直接框选截图，无需单独授予录屏权限。按 Esc 或右键取消；"
                                "无法截屏时也可以使用“从图片识别”。")
    def tray_clicked(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_settings()

    def settings_changed(self):
        self.window.apply()
        if not self.capturing:
            self.ball.setVisible(self.settings.show_ball)
        self.ball.update()
        if not self.ocr_busy:
            self.window.status.setText("正在保存…")
        self.save_timer.start()

    def save(self):
        self.save_timer.stop()
        self.window.apply()
        try:
            self.settings.save()
        except UserError as exc:
            self.show_error(exc)
            return False
        if not self.capturing:
            self.ball.setVisible(self.settings.show_ball)
        self.ball.update()
        if not self.ocr_busy:
            self.window.status.setText("设置已保存")
        return True

    def set_ocr_busy(self, busy, status=None):
        self.ocr_busy = busy
        self.window.set_ocr_busy(busy)
        self.ball.busy = busy
        self.ball.update()
        for action in self.menu.actions()[1:4] + self.ball_tasks[1:]:
            action.setEnabled(not busy)
        if status:
            self.window.status.setText(status)

    def start_job(self, function, callback):
        job = Job(function)
        self.jobs[job.identifier] = (job, callback)
        job.signals.finished.connect(self.job_finished)
        self.pool.start(job)

    @Slot(str, object, object)
    def job_finished(self, identifier, result, error):
        _, callback = self.jobs.pop(identifier)
        if not self.quitting:
            callback(result, error)
        if self.quitting and not self.jobs:
            self.app.quit()

    def claim_subtitle(self):
        self.presented += 1
        return self.presented

    def present(self, show):
        # Results never cover a capture; the latest one appears afterwards.
        if self.capturing:
            self.deferred = show
        else:
            show()

    def show_error(self, error):
        self.claim_subtitle()
        self.ball.set_mood("sad")
        self.window.status.setText(str(error))
        self.present(lambda: self.subtitle.show_result("", str(error), error=True))

    def configuration_missing(self):
        """AppDelegate.showConfigurationErrorIfNeeded."""
        if self.settings.is_configured:
            return False
        self.show_error(UserError(self.settings.configuration_hint))
        self.window.status.setText("需要配置")
        self.show_settings()
        return True

    def translate_clipboard(self):
        self.translate_text(QApplication.clipboard().text())

    def translate_text(self, text):
        if self.quitting:
            return
        if not text.strip():
            self.show_error(UserError("没有可翻译的文字，请先复制或输入文本。"))
            return
        if not self.save() or self.configuration_missing():
            return
        settings = deepcopy(self.settings)
        # Text already in the target language sends no request and shows no subtitle.
        if is_already(text, settings.target):
            self.claim_subtitle()
            self.present(self.subtitle.hide)
            self.ball.set_mood("idle")
            self.window.status.setText("无需翻译")
            return
        self.start_translation(text, settings)

    def start_translation(self, text, settings, finished=None):
        token = self.claim_subtitle()
        self.ball.set_mood("busy")
        self.window.status.setText("翻译中…")
        self.present(lambda: self.subtitle.show_loading("翻译中…"))

        def completed(result, error):
            if finished:
                finished()
            if token != self.presented:
                return
            if error:
                self.show_error(error)
            else:
                self.ball.set_mood("happy")
                self.window.status.setText("已翻译")
                self.present(lambda: self.subtitle.show_result(text, result))

        self.start_job(lambda: translate(text, settings), completed)

    def clipboard_changed(self):
        clipboard = QApplication.clipboard()
        # Every external copy translates, the same text included. Copies
        # from our own subtitle (Ctrl+C or copy_result) are not new input.
        if (self.settings.watch_clipboard and not self.quitting and
                not clipboard.ownsClipboard() and clipboard.text().strip()):
            self.translate_text(clipboard.text())

    def refresh_models(self):
        if not self.window.refresh.isEnabled() or self.quitting:
            return
        self.window.refresh.setEnabled(False)
        self.window.model_status.setText("正在读取本机模型…")

        def completed(models, error):
            self.window.refresh.setEnabled(True)
            if self.window.current_provider != "ollama":
                return
            self.window.model_status.setText(str(error) if error else
                                             ("没有已安装的模型，请先在 Ollama 安装模型。" if not models
                                              else f"找到 {len(models)} 个本机模型"))
            if not error:
                selected = self.window.model.currentText()
                self.window.model.clear()
                self.window.model.addItems(models)
                self.window.model.setCurrentIndex(models.index(selected) if selected in models else (0 if models else -1))

        self.start_job(list_models, completed)

    def quick_action(self, action):
        if action == "watch":
            self.toggle_watch()
        else:
            # Finish the mouse-release event (including Qt's implicit grab)
            # before transferring focus from the floating tool to fullscreen.
            QTimer.singleShot(0, lambda: self.capture(action == "ocr-translate",
                                                     prepare_fullscreen=True))

    def capture(self, translate_result, *, prepare_fullscreen=False):
        if self.ocr_busy or self.quitting or not self.save():
            return
        # Same order as runOCR: only OCR翻译 needs a translation service.
        if translate_result and self.configuration_missing():
            return
        settings = deepcopy(self.settings)
        self.set_ocr_busy(True, "请选择截图区域 · Esc 取消")
        self.capturing = True
        # A minimized settings window is already off screen; re-showing it would un-minimize it.
        self.capture_restore = [widget for widget in (self.window, self.ball, self.subtitle)
                                if widget.isVisible() and not widget.isMinimized()]
        for widget in self.capture_restore:
            if widget is self.subtitle and self.subtitle.timer.isActive():
                self.subtitle.remaining = max(1, self.subtitle.timer.remainingTime())
                self.subtitle.timer.stop()
            widget.hide()
        QTimer.singleShot(250, lambda: self.begin_capture(settings, translate_result,
                                                         prepare_fullscreen=prepare_fullscreen))

    def begin_capture(self, settings, translate_result, *, prepare_fullscreen=False):
        if self.quitting:
            return
        if self.wayland:
            self.start_job(lambda: self.recognized(capture_wayland(settings.ocr_languages),
                                                  settings.target, translate_result),
                           lambda result, error: self.capture_completed(result, error, settings, translate_result))
            return
        # Without a compositor transparent X11 windows render black, so keep
        # the existing capture path on those desktops.
        prepare_fullscreen = prepare_fullscreen and x11_compositing_active()
        try:
            for screen in QApplication.screens():
                # The ring path waits for native fullscreen mapping before
                # freezing; ordinary entry points keep their original order.
                screenshot = QPixmap() if prepare_fullscreen else screen.grabWindow(0)
                if not prepare_fullscreen and screenshot.isNull():
                    raise UserError("无法截取屏幕。请使用“从图片识别”，或检查桌面截屏权限。")
                selector = RegionSelector(screen, screenshot, settings.ball_skin)
                selector.completed.connect(lambda rect: self.region_selected(
                    crop_screens([(item.screen_geometry, item.screenshot) for item in self.selectors], rect),
                    settings, translate_result))
                selector.selection_changed.connect(self.selection_changed)
                selector.cancelled.connect(self.cancel_capture)
                self.selectors.append(selector)
                # GNOME constrains ordinary windows below its top panel.
                selector.showFullScreen()
                selector.raise_()
                selector.activateWindow()
            # Ignore deactivation caused by hiding our own windows before the
            # selector gains focus; later loss of focus cancels selection.
            self.selection_active = self.app.applicationState() == Qt.ApplicationState.ApplicationActive
            if prepare_fullscreen:
                self.prepare_capture_frames(tuple(self.selectors))
        except UserError as exc:
            self.capture_completed(None, exc)

    def prepare_capture_frames(self, selectors, attempts=40):
        # Timers must not revive an Esc-cancelled selection or a newer capture.
        if self.quitting or tuple(self.selectors) != selectors:
            return
        ready = any(item.isActiveWindow() for item in selectors) and all(
            item.isFullScreen() and
            item.mapToGlobal(QPoint(0, 0)) == item.screen_geometry.topLeft() and
            item.size() == item.screen_geometry.size() for item in selectors)
        if not ready:
            if attempts:
                QTimer.singleShot(50, lambda: self.prepare_capture_frames(selectors, attempts - 1))
            else:
                self.capture_completed(None, UserError("无法激活全屏截图，请重试或使用“从图片识别”。"))
            return
        # Let the compositor finish the focus/fullscreen transition.
        # The selectors remain transparent and ignore selection input until
        # all screen frames have been acquired.
        QTimer.singleShot(350, lambda: self.freeze_capture_frames(selectors))

    def freeze_capture_frames(self, selectors):
        if self.quitting or tuple(self.selectors) != selectors:
            return
        if not any(item.isActiveWindow() for item in selectors):
            self.cancel_capture()
            return
        frames = [item.screen().grabWindow(0) for item in selectors]
        if any(frame.isNull() for frame in frames):
            self.capture_completed(None, UserError("无法截取屏幕。请使用“从图片识别”，或检查桌面截屏权限。"))
            return
        # Freeze every screen before painting any preview (cross-screen crops
        # must never include another selector's mask or selection decoration).
        for selector, frame in zip(selectors, frames):
            selector.screenshot = frame
            selector.update()

    def selection_changed(self, rectangle):
        for selector in self.selectors:
            selector.selection = rectangle.translated(-selector.mapToGlobal(QPoint(0, 0))).intersected(selector.rect())
            selector.update()

    def close_selectors(self):
        self.selection_active = False
        for selector in self.selectors:
            selector.close()
            selector.deleteLater()
        self.selectors.clear()

    def restore_capture_windows(self):
        self.close_selectors()
        self.capturing = False
        deferred, self.deferred = self.deferred, None
        for widget in self.capture_restore:
            if widget is self.ball and not self.settings.show_ball:
                continue
            if widget is self.subtitle and deferred:
                continue
            previous = widget.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            if self.app.applicationState() != Qt.ApplicationState.ApplicationActive:
                widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            widget.show()
            widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, previous)
            if widget is self.subtitle and not self.subtitle.pinned and not self.subtitle.underMouse():
                self.subtitle.timer.start(self.subtitle.remaining)
        self.capture_restore.clear()
        if deferred:
            deferred()

    def cancel_capture(self):
        self.restore_capture_windows()
        self.set_ocr_busy(False, "已取消截图")

    def region_selected(self, image, settings, translate_result):
        self.close_selectors()
        self.window.status.setText("正在识别文字…")
        temporary = tempfile.TemporaryDirectory(prefix="prismtranslate-")
        path = Path(temporary.name) / "capture.png"
        if not image.save(str(path), "PNG"):
            temporary.cleanup()
            self.capture_completed(None, UserError("截图保存失败。"))
            return

        def operation():
            try:
                return self.recognized(recognize(path, settings.ocr_languages), settings.target,
                                       translate_result)
            finally:
                temporary.cleanup()

        self.start_job(operation, lambda result, error: self.capture_completed(
            result, error, settings, translate_result))

    @staticmethod
    def recognized(text, target, translate_result):
        """Run the target-language check in the OCR job, off the UI thread."""
        return text, translate_result and not is_already(text, target)

    def capture_completed(self, result, error, settings=None, translate_result=False):
        self.restore_capture_windows()
        if isinstance(error, CaptureCancelled):
            self.set_ocr_busy(False, "已取消截图")
            self.ball.set_mood("idle")
            return
        if error:
            self.set_ocr_busy(False)
            self.show_error(error)
            return
        text, needs_translation = result
        if needs_translation:
            # Like runOCR, OCR stays exclusive until its translation ends.
            self.start_translation(text, settings, finished=lambda: self.set_ocr_busy(False))
            return
        self.set_ocr_busy(False, "无需翻译" if translate_result else "已识别")
        self.claim_subtitle()
        self.ball.set_mood("happy")
        self.present(lambda: self.subtitle.show_result("", text))

    def open_image(self):
        if self.ocr_busy or self.quitting:
            return
        path, _ = QFileDialog.getOpenFileName(self.window, "选择要识别的图片", "",
                                              "图片 (*.png *.jpg *.jpeg *.tif *.tiff *.bmp)")
        if path and self.save():
            languages = self.settings.ocr_languages
            self.set_ocr_busy(True, "正在识别图片…")
            self.start_job(lambda: self.recognized(recognize(path, languages), "", False),
                           self.capture_completed)

    def action(self, action):
        if action == "primary":
            action = self.settings.mode
        if action == "translate":
            self.translate_clipboard()
        elif action in ("ocr", "ocr-translate"):
            self.capture(action == "ocr-translate")
        else:
            self.show_settings()

    def accept_connection(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            socket.setProperty("buffer", b"")
            socket.readyRead.connect(lambda socket=socket: self.read_command(socket))
            socket.disconnected.connect(socket.deleteLater)
            if socket.bytesAvailable():
                self.read_command(socket)

    def read_command(self, socket):
        buffer = socket.property("buffer") + bytes(socket.readAll())
        if len(buffer) > 64:
            socket.disconnectFromServer()
            return
        socket.setProperty("buffer", buffer)
        if b"\n" in buffer:
            action = buffer.split(b"\n", 1)[0].decode("ascii", errors="ignore")
            if action in ("settings", "primary", "translate", "ocr", "ocr-translate"):
                self.action(action)
            socket.disconnectFromServer()

    def quit(self):
        self.quitting = True
        self.ball.cancel_gesture()
        self.save_timer.stop()
        self.close_selectors()
        if self.jobs:
            self.window.status.setText("等待当前请求结束后退出…")
            self.window.setEnabled(False)
            self.window.show()
        else:
            self.app.quit()

    def cleanup(self):
        self.close_selectors()
        self.capturing = False
        self.ball.timer.stop()
        self.ball.cancel_gesture()
        self.ball.ring.bubble.close()
        self.ball.ring.close()
        self.save_timer.stop()
        if self.hotkey:
            self.hotkey.close()
        if self.pointer_monitor:
            self.pointer_monitor.close()
        self.server.close()
        try:
            self.settings.save()
        except UserError as exc:
            print(str(exc), file=sys.stderr)


def ipc_path(runtime):
    """Keep normal endpoints stable; shorten paths that cannot fit sun_path."""
    runtime = Path(runtime).absolute()
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = runtime / "prismtranslate.sock"
    # Linux sockaddr_un has 108 bytes, including the terminating NUL.
    if len(os.fsencode(path)) <= 107:
        return path
    identifier = hashlib.sha256(os.fsencode(runtime)).hexdigest()[:16]
    directory = Path("/tmp") / ("prismtranslate-{}-{}".format(os.getuid(), identifier))
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    status = directory.lstat()
    if (not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid()
            or stat.S_IMODE(status.st_mode) != 0o700):
        raise UserError("本机操作入口目录不安全，请检查：" + str(directory))
    return directory / "ipc.sock"


def main():
    parser = argparse.ArgumentParser(description="棱镜翻译 Linux 桌面端")
    parser.add_argument("--action", choices=("settings", "primary", "translate", "ocr", "ocr-translate"))
    parser.add_argument("--smoke-test", action="store_true", help="创建窗口后退出，不调用真实翻译服务")
    args = parser.parse_args()
    app = QApplication(sys.argv[:1])
    app.setApplicationName("PrismTranslate")
    app.setQuitOnLastWindowClosed(False)
    apply_theme(app)
    app.paletteChanged.connect(lambda *_: apply_theme(app))
    if args.smoke_test:
        settings = Settings()
        window = SettingsWindow(settings)
        subtitle = Subtitle(settings)
        subtitle.show_result("Hello <b>world</b>", "你好 <b>世界</b>\nLinux 字幕测试")
        window.show()
        app.processEvents()
        assert subtitle.result.toPlainText() == "你好 <b>世界</b>\nLinux 字幕测试"
        assert window.minimumWidth() == 480
        print(json.dumps({"platform": app.platformName(), "python": sys.version.split()[0],
                          "windows": "settings, subtitle", "result": "passed"}))
        return 0
    try:
        settings = Settings.load()
        settings.reduce_motion = settings.reduce_motion or system_reduce_motion()
    except UserError as exc:
        QMessageBox.critical(None, "无法读取设置", str(exc))
        return 1
    try:
        server_name = str(ipc_path(os.environ.get("XDG_RUNTIME_DIR", config_path().parent)))
    except (OSError, UserError) as exc:
        print("无法准备本机操作入口：" + str(exc), file=sys.stderr)
        return 1
    lock = QLockFile(server_name + ".lock")
    if not lock.tryLock(0):
        socket = QLocalSocket()
        socket.connectToServer(server_name)
        if not socket.waitForConnected(2000):
            print("已有实例正在启动或无响应，请稍后重试。", file=sys.stderr)
            return 1
        # Launching again without an action brings settings forward.
        socket.write(((args.action or "settings") + "\n").encode("ascii"))
        socket.waitForBytesWritten(2000)
        socket.disconnectFromServer()
        return 0
    QLocalServer.removeServer(server_name)
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(server_name):
        print("无法创建本机操作入口：" + server.errorString(), file=sys.stderr)
        return 1
    controller = Controller(app, settings, server)
    if args.action:
        QTimer.singleShot(0, lambda: controller.action(args.action))
    try:
        return app.exec()
    finally:
        lock.unlock()


if __name__ == "__main__":
    sys.exit(main())
