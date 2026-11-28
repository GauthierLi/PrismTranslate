"""Floating windows beside another app's focus window under Mutter.

Regression for LIWE-16 on GNOME:
- Mutter marks a managed window demands-attention when it maps beside another
  app's focus window, and Ubuntu Dock then reveals for 3 seconds. The ball and
  subtitle must never get that state, also while settings is minimized.
- Under Qt scaling, a click or drag-select inside the subtitle must keep it
  shown, Ctrl+C must copy, and an outside click must still close it.
- Hovering, holding a drag-select (also past the edge) and the context menu
  keep the subtitle longer than its auto-hide time. Leaving restarts the full
  time. Real xdotool input only: Qt sends Leave for the grab cases.
- Leaving restarts the full time also when Qt loses Enter and Leave, as seen
  on GNOME 42.9 when a new result grows under a still pointer.

Run once with QT_SCALE_FACTOR=1 and once with QT_SCALE_FACTOR=2. xdotool takes
device pixels; this fixture converts from Qt's logical coordinates.
"""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from PySide6.QtCore import QEvent, QObject, QPoint
from PySide6.QtNetwork import QLocalServer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import prismtranslate.app as application
from prismtranslate.app import Controller
from prismtranslate.core import Settings

application.recognize = lambda path, languages: "hello world"
app = QApplication([])
app.setQuitOnLastWindowClosed(False)
SCALE = app.primaryScreen().devicePixelRatio()


def until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert condition(), "floating fixture timed out"


def xprop(widget, *names):
    return subprocess.run(["xprop", "-id", str(int(widget.winId())), *names],
                          text=True, capture_output=True).stdout


def xdotool(*arguments):
    subprocess.run(["xdotool", *arguments], check=True)
    QTest.qWait(120)


def pointer(point):
    xdotool("mousemove", str(round(point.x() * SCALE)), str(round(point.y() * SCALE)))


def override_redirect(widget):
    info = subprocess.run(["xwininfo", "-id", str(int(widget.winId()))],
                          text=True, capture_output=True, check=True).stdout
    return "Override Redirect State: yes" in info


until(lambda: b"window id" in subprocess.run(
    ["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"], capture_output=True).stdout)
with tempfile.TemporaryDirectory() as temporary:
    server = QLocalServer()
    assert server.listen(str(Path(temporary) / "fixture.sock"))
    controller = Controller(app, Settings(), server)
    window, ball, subtitle = controller.window, controller.ball, controller.subtitle
    other = spies = None
    try:
        # Startup keeps settings closed when the ball is an entry point.
        assert ball.isVisible() and not window.isVisible()
        controller.show_settings()
        until(lambda: "_NET_WM_ALLOWED_ACTIONS(ATOM)" in xprop(window, "_NET_WM_ALLOWED_ACTIONS"))
        QTest.qWait(300)
        for _ in range(5):
            xdotool("windowminimize", str(int(window.winId())))
            QTest.qWait(600)
            if "Iconic" in xprop(window, "WM_STATE"):
                break
        assert "Iconic" in xprop(window, "WM_STATE")
        # A screen-sized foreign window overlaps every floating window.
        other = subprocess.Popen(["xmessage", "-geometry", "1280x900+0+0", "other application"])
        identifier = subprocess.run(["xdotool", "search", "--sync", "--name", "xmessage"],
                                    text=True, capture_output=True, check=True).stdout.split()[0]
        spies = [subprocess.Popen(["stdbuf", "-oL", "xprop", "-spy", "-id", str(int(widget.winId())),
                                   "_NET_WM_STATE"], stdout=subprocess.PIPE, text=True)
                 for widget in (ball, subtitle, window)]
        for spy in spies:
            flags = fcntl.fcntl(spy.stdout, fcntl.F_GETFL)
            fcntl.fcntl(spy.stdout, fcntl.F_SETFL, flags | os.O_NONBLOCK)

        def attention():
            count = 0
            for spy in spies:
                try:
                    count += (spy.stdout.read() or "").count("DEMANDS_ATTENTION")
                except (BlockingIOError, TypeError):
                    pass
            return count

        def focus_other():
            subtitle.hide()
            QTest.qWait(200)
            # Mutter may drop a timestamp-0 activation; --sync would wait forever.
            xdotool("windowactivate", identifier)
            QTest.qWait(500)
            attention()

        def selector_ready():
            until(lambda: bool(controller.selectors) and
                  any(item.isActiveWindow() for item in controller.selectors), 6)

        cases = {}
        focus_other()
        subtitle.show_loading("翻译中…")
        QTest.qWait(1500)
        cases["subtitle_loading"] = attention()
        focus_other()
        subtitle.show_result("hello", "你好")
        QTest.qWait(1500)
        cases["subtitle_result"] = attention()
        for name in ("capture_cancel", "ring_cancel", "capture_complete"):
            focus_other()
            if name == "ring_cancel":
                controller.quick_action("ocr")
            else:
                controller.capture(False)
            selector_ready()
            QTest.qWait(700 if name == "ring_cancel" else 300)
            if name == "capture_complete":
                geometry = app.primaryScreen().geometry()
                pointer(QPoint(geometry.width() // 4, geometry.height() - 90))
                xdotool("mousedown", "1")
                for step in range(1, 11):
                    pointer(QPoint(geometry.width() // 4 + step * geometry.width() // 20,
                                   geometry.height() - 20))
                xdotool("mouseup", "1")
                until(lambda: not controller.capturing and not controller.jobs, 8)
                assert subtitle.result.toPlainText() == "hello world"
            else:
                xdotool("key", "Escape")
                until(lambda: not controller.capturing)
            QTest.qWait(1500)
            assert ball.isVisible() and not controller.ocr_busy, name
            cases[name] = attention()
        assert override_redirect(ball) and override_redirect(subtitle)
        assert not any(cases.values()), cases
        assert "Iconic" in xprop(window, "WM_STATE"), "settings left the minimized state"

        selection = {}
        for name in ("click", "drag", "copy", "outside"):
            focus_other()
            QApplication.clipboard().clear()
            subtitle.show_result("Hello world, this is a long original sentence",
                                 "你好世界，这是一段比较长的译文用于测试选择")
            QTest.qWait(400)
            viewport = subtitle.result.viewport()
            start = viewport.mapToGlobal(viewport.rect().topLeft()) + QPoint(20, 12)
            if name == "click":
                pointer(start + QPoint(80, 0))
                xdotool("click", "1")
            elif name in ("drag", "copy"):
                pointer(start)
                xdotool("mousedown", "1")
                for offset in range(10, 200, 30):
                    pointer(start + QPoint(offset, 0))
                xdotool("mouseup", "1")
                if name == "copy":
                    xdotool("key", "ctrl+c")
            else:
                pointer(QPoint(20, 20))
                xdotool("click", "1")
            QTest.qWait(500)
            selected = subtitle.result.textCursor().selectedText()
            selection[name] = {"visible": subtitle.isVisible(), "selected": bool(selected)}
            if name == "outside":
                assert not subtitle.isVisible(), name
            else:
                assert subtitle.isVisible(), name
            if name in ("drag", "copy"):
                assert selected, name
            if name == "copy":
                assert QApplication.clipboard().text() == selected

        def stays(seconds):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                QTest.qWait(50)
                assert subtitle.isVisible(), "subtitle closed early"

        def leave(milliseconds):
            # Leaving restarts the full auto-hide time. The precise timer
            # never closes it early; timing starts before the pointer moves.
            began = time.monotonic()
            pointer(outside)
            until(lambda: not subtitle.isVisible(), milliseconds / 1000 + 2)
            elapsed = (time.monotonic() - began) * 1000
            assert elapsed >= milliseconds, elapsed
            return round(elapsed)

        controller.settings.seconds = 2
        longer = controller.settings.seconds + 1.5
        outside = QPoint(20, 20)
        keep = {}
        focus_other()
        QApplication.clipboard().clear()
        subtitle.show_result("Hello world, this is a long original sentence",
                             "你好世界，这是一段比较长的译文用于测试选择")
        viewport = subtitle.result.viewport()
        start = viewport.mapToGlobal(viewport.rect().topLeft()) + QPoint(20, 12)
        pointer(start + QPoint(40, 0))
        stays(longer)
        keep["hover"] = "passed"
        pointer(start)
        xdotool("mousedown", "1")
        for offset in range(10, 200, 30):
            pointer(start + QPoint(offset, 0))
        stays(longer)
        # Past the right edge while still holding, then back inside.
        pointer(QPoint(subtitle.geometry().right() + 60, start.y()))
        stays(longer)
        pointer(start + QPoint(190, 0))
        xdotool("mouseup", "1")
        stays(longer)
        selected = subtitle.result.textCursor().selectedText()
        assert selected
        xdotool("key", "ctrl+c")
        assert QApplication.clipboard().text() == selected
        keep["press_drag_release"] = "passed"
        QApplication.clipboard().clear()
        pointer(start + QPoint(60, 0))
        xdotool("click", "3")
        until(lambda: subtitle.owns(QApplication.activePopupWidget()))
        stays(longer)
        menu = QApplication.activePopupWidget()
        copy = next(action for action in menu.actions() if action.objectName() == "edit-copy")
        pointer(menu.mapToGlobal(menu.actionGeometry(copy).center()))
        xdotool("click", "1")
        until(lambda: QApplication.activePopupWidget() is None)
        assert QApplication.clipboard().text() == selected and subtitle.isVisible()
        keep["context_menu_copy"] = "passed"
        pointer(start + QPoint(40, 0))
        stays(1)
        keep["leave_hide_ms"] = leave(controller.settings.seconds * 1000)
        # A new result replaces the text while hovered and keeps the rules.
        subtitle.show_result("first", "第一条结果")
        pointer(subtitle.result.viewport().mapToGlobal(QPoint(10, 10)))
        stays(1)
        subtitle.show_result("second", "第二条结果")
        assert subtitle.result.toPlainText() == "第二条结果"
        pointer(subtitle.result.viewport().mapToGlobal(QPoint(10, 10)))
        stays(longer)
        keep["new_result_leave_hide_ms"] = leave(controller.settings.seconds * 1000)

        class LoseCrossing(QObject):
            def eventFilter(self, watched, event):
                return watched is subtitle and event.type() in (QEvent.Type.Enter, QEvent.Type.Leave)

        # Hover past one auto-hide cycle with Enter and Leave lost.
        lose = LoseCrossing()
        subtitle.installEventFilter(lose)
        subtitle.show_result("third", "第三条结果")
        pointer(subtitle.geometry().center())
        stays(longer)
        keep["lost_crossing_leave_hide_ms"] = leave(controller.settings.seconds * 1000)
        subtitle.removeEventFilter(lose)
        print(json.dumps({"wm": "Mutter --x11", "scale": SCALE, "settings": "minimized",
                          "demands_attention": cases, "override_redirect": True,
                          "subtitle_pointer": selection, "subtitle_keep": keep,
                          "result": "passed"}, ensure_ascii=False))
    finally:
        for process in (spies or []) + ([other] if other else []):
            process.kill()
        controller.cleanup()
        for widget in app.topLevelWidgets():
            widget.hide()
