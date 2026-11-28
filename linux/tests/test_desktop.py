import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QClipboard, QColor, QFont, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea

from prismtranslate.app import Controller
from prismtranslate.core import Settings, UserError
from prismtranslate.desktop import X11Hotkey, recognize
from prismtranslate.views import RegionSelector, SettingsWindow, Subtitle
import test_core


APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


def until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        APP.processEvents()
        QTest.qWait(10)
    assert condition(), "asynchronous operation timed out"


class DesktopTests(unittest.TestCase):
    def tearDown(self):
        for widget in APP.topLevelWidgets():
            widget.hide()
        APP.processEvents()

    def test_subtitle_plain_text_pin_copy_and_long_content(self):
        overlay = Subtitle(Settings())
        overlay.show_result("source", "<b>not markup</b>\n" + "Long text " * 500)
        self.assertIn("<b>not markup</b>", overlay.result.toPlainText())
        self.assertLessEqual(overlay.height(), APP.primaryScreen().availableGeometry().height())
        overlay.pin.click()
        self.assertTrue(overlay.pinned)
        self.assertFalse(overlay.timer.isActive())
        overlay.copy_result()
        self.assertEqual(APP.clipboard().text(), overlay.result.toPlainText())
        overlay.pin.click()
        self.assertFalse(overlay.pinned)
        overlay.deleteLater()

    def test_provider_profiles_survive_switching(self):
        window = SettingsWindow(Settings())
        window.api_key.setText("openai-test")
        window.model.setEditText("model-one")
        window.provider.setCurrentIndex(window.provider.findData("anthropic"))
        window.api_key.setText("anthropic-test")
        window.provider.setCurrentIndex(window.provider.findData("openai"))
        self.assertEqual(window.api_key.text(), "openai-test")
        self.assertEqual(window.model.currentText(), "model-one")
        window.deleteLater()

    def test_small_settings_window_scrolls_to_all_controls(self):
        window = SettingsWindow(Settings())
        window.resize(480, 500)
        window.show()
        QTest.qWait(30)
        scroll = window.findChild(QScrollArea)
        for widget in (window.clipboard_button, window.save_button, window.test_button):
            scroll.ensureWidgetVisible(widget)
            APP.processEvents()
            rectangle = QRect(widget.mapTo(scroll.viewport(), QPoint(0, 0)), widget.size())
            self.assertTrue(scroll.viewport().rect().intersects(rectangle))
        window.deleteLater()

    def test_high_dpi_reverse_selection_uses_physical_pixels(self):
        image = QPixmap(800, 600)
        image.fill(QColor("white"))
        image.setDevicePixelRatio(2)
        selector = RegionSelector(APP.primaryScreen(), image)
        selected = []
        selector.selected.connect(selected.append)

        def event(kind, x, y, buttons):
            return QMouseEvent(kind, QPointF(x, y), QPointF(x, y),
                               Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier)

        selector.mousePressEvent(event(QMouseEvent.Type.MouseButtonPress, 100, 80, Qt.MouseButton.LeftButton))
        selector.mouseMoveEvent(event(QMouseEvent.Type.MouseMove, 30, 20, Qt.MouseButton.LeftButton))
        selector.mouseReleaseEvent(event(QMouseEvent.Type.MouseButtonRelease, 30, 20, Qt.MouseButton.NoButton))
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].width(), 140)
        self.assertEqual(selected[0].height(), 120)
        selector.deleteLater()

    def test_preparing_selector_ignores_drag_but_allows_cancel(self):
        selector = RegionSelector(APP.primaryScreen(), QPixmap())
        selected, cancelled = [], []
        selector.selected.connect(selected.append)
        selector.cancelled.connect(lambda: cancelled.append(True))
        QTest.mousePress(selector, Qt.MouseButton.LeftButton, pos=QPoint(30, 20))
        QTest.mouseMove(selector, QPoint(100, 80))
        QTest.mouseRelease(selector, Qt.MouseButton.LeftButton, pos=QPoint(100, 80))
        self.assertIsNone(selector.start)
        self.assertFalse(selected)
        QTest.mouseClick(selector, Qt.MouseButton.RightButton)
        QTest.keyClick(selector, Qt.Key.Key_Escape)
        self.assertEqual(len(cancelled), 2)
        selector.deleteLater()

    @unittest.skipUnless(shutil.which("tesseract"), "Tesseract not installed")
    def test_real_tesseract_ocr_and_missing_language(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "text.png"
            image = QImage(1000, 180, QImage.Format.Format_RGB32)
            image.fill(QColor("white"))
            painter = QPainter(image)
            painter.setPen(QColor("black"))
            font = QFont("DejaVu Sans")
            font.setPixelSize(54)
            painter.setFont(font)
            painter.drawText(30, 110, "Hello PrismTranslate")
            painter.end()
            image.save(str(path))
            text = recognize(path, "eng")
            self.assertIn("Hello", text)
            self.assertIn("Prism", text)
            with self.assertRaises(UserError):
                recognize(path, "not_installed")

    @unittest.skipUnless(APP.platformName() == "xcb" and shutil.which("xdotool"),
                         "requires X11 and xdotool")
    def test_real_x11_global_hotkey(self):
        hotkey = X11Hotkey()
        received = []
        hotkey.activated.connect(lambda: received.append(True))
        try:
            subprocess.run(["xdotool", "key", "ctrl+shift+t"], check=True)
            until(lambda: bool(received), 3)
            self.assertEqual(len(received), 1)
        finally:
            hotkey.close()

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("dbus-run-session"),
                         "requires a Linux D-Bus session")
    def test_screenshot_portal_protocol(self):
        subprocess.run(["dbus-run-session", "--", sys.executable,
                        str(Path(__file__).parent / "portal_fixture.py")], check=True, timeout=15)


class ControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_core.CoreTests.setUpClass()
        cls.url = test_core.CoreTests.url

    @classmethod
    def tearDownClass(cls):
        test_core.CoreTests.tearDownClass()

    def test_async_translation_and_local_command(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": temporary, "XDG_RUNTIME_DIR": temporary,
            "XDG_SESSION_TYPE": "wayland",
        }):
            settings = Settings()
            settings.profiles["openai"] = {"base_url": self.url + "/v1", "api_key": "test-key", "model": "test"}
            server = QLocalServer()
            name = str(Path(temporary) / "test.sock")
            self.assertTrue(server.listen(name))
            controller = Controller(APP, settings, server)
            try:
                # The tray or ball is an entry point, so startup opens no settings.
                self.assertFalse(controller.window.isVisible())
                controller.translate_text("Hello world")
                self.assertEqual(controller.subtitle.result.toPlainText(), "翻译中…")
                self.assertEqual(controller.window.status.text(), "翻译中…")
                until(lambda: not controller.jobs)
                self.assertEqual(controller.subtitle.result.toPlainText(), "你好世界")
                self.assertEqual(controller.window.status.text(), "已翻译")
                # Translations run in parallel and never disable OCR.
                count = len(test_core.Handler.records)
                controller.translate_text("Hello world")
                controller.translate_text("Good morning")
                self.assertEqual(len(controller.jobs), 2)
                self.assertFalse(controller.ocr_busy)
                self.assertTrue(controller.window.ocr_button.isEnabled())
                until(lambda: not controller.jobs)
                self.assertEqual(len(test_core.Handler.records), count + 2)
                self.assertEqual(controller.subtitle.original.toPlainText(), "Good morning")
                received = []
                controller.action = received.append
                socket = QLocalSocket()
                socket.connectToServer(name)
                self.assertTrue(socket.waitForConnected(1000))
                # Deliberate fragmented IPC input.
                socket.write(b"trans")
                socket.waitForBytesWritten(1000)
                APP.processEvents()
                socket.write(b"late\n")
                socket.waitForBytesWritten(1000)
                until(lambda: bool(received))
                self.assertEqual(received, ["translate"])
                socket.disconnectFromServer()
                # A Wayland session may use Qt's xcb backend through XWayland;
                # screen capture must still use the portal.
                self.assertTrue(controller.wayland)
                with patch("prismtranslate.app.capture_wayland", return_value="screen text") as portal:
                    controller.capture(False)
                    self.assertTrue(controller.ocr_busy)
                    # OCR is exclusive: entries are disabled, translation is not.
                    self.assertFalse(controller.window.ocr_button.isEnabled())
                    self.assertFalse(controller.ball_tasks[1].isEnabled())
                    self.assertFalse(controller.menu.actions()[2].isEnabled())
                    self.assertTrue(controller.ball_tasks[0].isEnabled())
                    self.assertTrue(controller.window.clipboard_button.isEnabled())
                    controller.capture(True)
                    until(lambda: not controller.ocr_busy)
                    portal.assert_called_once()
                    self.assertEqual(controller.subtitle.result.toPlainText(), "screen text")
                    self.assertEqual(controller.window.status.text(), "已识别")
                    self.assertTrue(controller.ball_tasks[1].isEnabled())
                    # OCR翻译: recognition, then "翻译中…", then the translation.
                    loading = []
                    show_loading = controller.subtitle.show_loading
                    with patch.object(controller.subtitle, "show_loading",
                                      lambda text: (loading.append((text, controller.ocr_busy)),
                                                    show_loading(text))):
                        controller.capture(True)
                        until(lambda: not controller.ocr_busy)
                    # The local server may answer before a poll sees the loading state.
                    self.assertEqual(loading, [("翻译中…", True)])
                    self.assertEqual(controller.subtitle.original.toPlainText(), "screen text")
                    self.assertEqual(controller.subtitle.result.toPlainText(), "你好世界")
                    self.assertEqual(controller.window.status.text(), "已翻译")
                selector = RegionSelector(APP.primaryScreen(), APP.primaryScreen().grabWindow(0))
                controller.selectors = [selector]
                controller.capture_restore = [controller.window]
                controller.window.hide()
                controller.selection_active = True
                controller.set_ocr_busy(True)
                controller.application_state_changed(Qt.ApplicationState.ApplicationInactive)
                self.assertFalse(controller.selectors)
                self.assertFalse(controller.ocr_busy)
                self.assertTrue(controller.window.isVisible())
                controller.window.watch.setChecked(True)
                controller.save()
                count = len(test_core.Handler.records)
                # Another application's copies: every change translates, the
                # same text included, without a debounce.
                with patch.object(QClipboard, "ownsClipboard", return_value=False):
                    for _ in range(2):
                        APP.clipboard().setText("Live clipboard translation")
                        APP.processEvents()
                    until(lambda: not controller.jobs)
                self.assertEqual(len(test_core.Handler.records), count + 2)
                controller.subtitle.copy_result()
                QTest.qWait(600)
                APP.processEvents()
                self.assertEqual(len(test_core.Handler.records), count + 2,
                                 "copying a translation must not start a translation loop")
                controller.window.watch.setChecked(False)
                controller.save()
                count = len(test_core.Handler.records)
                controller.translate_text("这是一段完整的中文句子，用来验证同语言文本不会发起网络翻译请求。")
                # The target-language check runs first: no loading subtitle.
                self.assertFalse(controller.jobs)
                self.assertEqual(len(test_core.Handler.records), count)
                self.assertFalse(controller.subtitle.isVisible())
                self.assertEqual(controller.window.status.text(), "无需翻译")
                # Closing immediately after disabling the ball must not lose
                # the last entry point while the save timer is still pending.
                controller.window.ball.setChecked(False)
                self.assertFalse(controller.settings.show_ball)
                controller.window.close()
                self.assertTrue(controller.window.isVisible())
                controller.window.ball.setChecked(True)
                self.assertTrue(controller.ball.isVisible())
                controller.capturing = True
                controller.ball.hide()
                controller.settings_changed()
                controller.save()
                self.assertFalse(controller.ball.isVisible())
                controller.capture_restore = [controller.ball]
                controller.window.ball.setChecked(False)
                controller.restore_capture_windows()
                self.assertFalse(controller.ball.isVisible())
                self.assertFalse(controller.capturing)
                # Unconfigured service: the macOS hint, before language checks
                # and before capture; settings opens.
                controller.window.hide()
                controller.settings.profiles["openai"]["api_key"] = " "
                controller.window.restore_profile()
                count = len(test_core.Handler.records)
                hint = "请先在设置中填写 API Key、接口地址和模型。"
                for request in (lambda: controller.translate_text("这是一段完整的中文句子。"),
                                lambda: controller.capture(True)):
                    controller.window.hide()
                    request()
                    self.assertEqual(controller.subtitle.result.toPlainText(), hint)
                    self.assertEqual(controller.window.status.text(), "需要配置")
                    self.assertTrue(controller.window.isVisible())
                    self.assertFalse(controller.ocr_busy or controller.jobs)
                self.assertEqual(len(test_core.Handler.records), count)
            finally:
                controller.settings.watch_clipboard = False
                controller.cleanup()
                for widget in (controller.window, controller.ball, controller.subtitle,
                               controller.menu, controller.ball_menu):
                    widget.deleteLater()
                controller.tray.hide()
                controller.deleteLater()
                APP.processEvents()


if __name__ == "__main__":
    unittest.main()
