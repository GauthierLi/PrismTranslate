"""Minimize and restore the settings window under Mutter, GNOME's window manager.

Mutter only minimizes NORMAL windows. Openbox does not apply that rule, so this
fixture runs against `mutter --x11`. GNOME Shell and Ubuntu Dock are absent;
restoring from the Dock icon still needs a real GNOME session.
"""

import json
from pathlib import Path
import subprocess
import tempfile
import time

from PySide6.QtCore import Qt
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from prismtranslate.app import Controller
from prismtranslate.core import Settings
from prismtranslate.desktop import x11_server_time

app = QApplication([])
app.setQuitOnLastWindowClosed(False)


def until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert condition(), "minimize fixture timed out"


def xprop(widget, *names):
    return subprocess.run(["xprop", "-id", str(int(widget.winId())), *names],
                          text=True, capture_output=True, check=True).stdout


def iconic(widget):
    return "Iconic" in xprop(widget, "WM_STATE")


def minimize(widget):
    # xdotool sends WM_CHANGE_STATE(IconicState): Mutter's minimize path, the
    # same one the title bar button uses. A just-restored window can still
    # receive Qt's queued activation, which un-minimizes it, so allow retries.
    for _ in range(5):
        subprocess.run(["xdotool", "windowminimize", str(int(widget.winId()))], check=True)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            QTest.qWait(20)
            if iconic(widget) and widget.isMinimized():
                return
    raise AssertionError("settings window did not minimize")


def restored(widget):
    # Mutter 46 drops a minimize request sent before it has refocused the window.
    # X delivers FocusIn after WM_STATE, so an active Qt window has also seen
    # the restore. Minimizing earlier leaves Qt's cached state minimized.
    return (not iconic(widget) and not widget.isMinimized() and widget.isVisible() and
            widget.isActiveWindow() and "_NET_WM_STATE_FOCUSED" in xprop(widget, "_NET_WM_STATE"))


until(lambda: b"window id" in subprocess.run(
    ["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"], capture_output=True).stdout)
with tempfile.TemporaryDirectory() as temporary:
    server = QLocalServer()
    endpoint = str(Path(temporary) / "fixture.sock")
    assert server.listen(endpoint)
    controller = Controller(app, Settings(), server)
    window = controller.window
    other = None
    try:
        # The ball is an entry point, so startup opens no settings window.
        assert controller.ball.isVisible() and not window.isVisible()
        controller.show_settings()
        until(lambda: "_NET_WM_ALLOWED_ACTIONS(ATOM)" in xprop(window, "_NET_WM_ALLOWED_ACTIONS"))
        properties = xprop(window, "_NET_WM_WINDOW_TYPE", "WM_TRANSIENT_FOR", "_NET_WM_ALLOWED_ACTIONS")
        assert "_NET_WM_WINDOW_TYPE_DIALOG" not in properties, properties
        assert "WM_TRANSIENT_FOR:  not found" in properties, properties
        assert "_NET_WM_ACTION_MINIMIZE" in properties, properties
        minimize(window)
        # Tray, menu and `--action settings` all restore through show_settings.
        controller.show_settings()
        until(lambda: restored(window))
        # Capturing while minimized must not pop the window back afterwards.
        minimize(window)
        controller.capture(False)
        assert window not in controller.capture_restore
        until(lambda: bool(controller.selectors), 3)
        controller.cancel_capture()
        until(lambda: not controller.capturing)
        QTest.qWait(300)
        assert iconic(window) and window.isMinimized()
        controller.show_settings()
        until(lambda: restored(window))
        # `--action settings` and a relaunch arrive over IPC without input,
        # while the user types in another app. GTK apps publish each key press
        # as _NET_WM_USER_TIME; Mutter refuses activations stamped earlier.
        other = subprocess.Popen(["xmessage", "-geometry", "600x400+600+300", "other application"])
        identifier = subprocess.run(["xdotool", "search", "--sync", "--name", "xmessage"],
                                    text=True, capture_output=True, check=True).stdout.split()[0]
        for _ in range(3):
            minimize(window)
            QTest.qWait(300)
            # Read the time through xmessage's window. Qt sees property changes
            # on its own window and would refresh its stale timestamp.
            subprocess.run(["xprop", "-id", identifier, "-f", "_NET_WM_USER_TIME", "32c", "-set",
                            "_NET_WM_USER_TIME", str(x11_server_time(int(identifier)))], check=True)
            QTest.qWait(300)
            socket = QLocalSocket()
            socket.connectToServer(endpoint)
            assert socket.waitForConnected(1000)
            socket.write(b"settings\n")
            assert socket.waitForBytesWritten(1000)
            until(lambda: restored(window))
            socket.close()
        # Without a tray and ball, closing must still be refused.
        app.setProperty("has_tray", False)
        controller.settings.show_ball = False
        window.close()
        assert window.isVisible()
        print(json.dumps({"wm": "Mutter --x11", "window_type": "NORMAL",
                          "allowed_minimize": True, "minimize": "passed",
                          "restore_show_settings": "passed", "capture_keeps_minimized": "passed",
                          "ipc_restore_over_other_app": "3/3",
                          "close_guard_without_tray": "passed", "result": "passed"}))
    finally:
        if other:
            other.kill()
        controller.cleanup()
        for widget in app.topLevelWidgets():
            widget.hide()
