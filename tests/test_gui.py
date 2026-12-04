"""Offscreen smoke test for the Qt window with a fake core."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")
from PySide6.QtCore import QBuffer, QIODevice, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from tests.test_core import FakeCam, FakeFrames  # noqa: E402
from linkbot.core import BotCore, VideoConfig  # noqa: E402


def wait_for(cond, timeout_ms=3000):
    for _ in range(timeout_ms // 20):
        if cond():
            return True
        QTest.qWait(20)
    return cond()


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _jpeg() -> bytes:
    img = QImage(64, 36, QImage.Format_RGB32)
    img.fill(QColor(200, 30, 30))
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "JPG")
    return bytes(buf.data())


def test_window_shows_status_frames_and_keys(app):
    from linkbot.gui import MainWindow
    cams = []
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: cams.append(FakeCam(i)) or cams[-1],
                   frame_source_factory=FakeFrames, poll_interval=0.02)
    win = MainWindow(core)
    core.start()
    win.show()
    try:
        wait_for(lambda: win.st["link"].text() == "Streaming", 3000)
        assert win.st["serial"].text() == "Serial SN1"
        assert win.st["link"].text() == "Streaming"
        core._frame(_jpeg(), 0.0)
        wait_for(lambda: win.video._img is not None, 3000)
        assert win.video._img is not None and win.video._img.width() == 64
        QTest.keyPress(win, Qt.Key_Left)
        QTest.keyRelease(win, Qt.Key_Left)
        wait_for(lambda: ("stop",) in cams[0].calls, 3000)
        assert ("move", -1, 0, 5) in cams[0].calls and ("stop",) in cams[0].calls
    finally:
        win.close()
    assert cams[0].calls[-1] == ("close",)


def test_slider_click_commits_and_does_not_bounce(app):
    from linkbot.gui import MainWindow
    cams = []
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: cams.append(FakeCam(i)) or cams[-1],
                   frame_source_factory=FakeFrames, poll_interval=0.02)
    win = MainWindow(core)
    core.start()
    win.resize(1280, 760)
    win.show()
    try:
        wait_for(lambda: win.st["serial"].text() == "Serial SN1")
        s = win.pan
        # click on the groove at ~75% of its width -> jump there (not a page step)
        x = int(s.width() * 0.75)
        QTest.mouseClick(s, Qt.LeftButton, pos=s.rect().center().__class__(x, s.height() // 2))
        expected = s.value()
        assert expected > 50, expected  # jumped well past one page step from 0
        assert wait_for(lambda: any(c[0] == "goto" and round(c[1]) == expected for c in cams[0].calls))
        QTest.qWait(2000)  # several status polls later the slider must still be there
        assert s.value() == expected
        # wheel / programmatic change commits after the debounce
        s.setValue(-20)
        assert wait_for(lambda: ("goto", -20, 0) in [(c[0], round(c[1]), round(c[2])) for c in cams[0].calls])
    finally:
        win.close()


def test_resolution_combo_switches_video(app):
    from linkbot.gui import MainWindow
    cams = []
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: cams.append(FakeCam(i)) or cams[-1],
                   frame_source_factory=FakeFrames, poll_interval=0.02)
    win = MainWindow(core)
    core.start()
    win.show()
    try:
        assert wait_for(lambda: win.res.count() == 3)
        assert win.res.currentData() == "1280x720" and win.rate.currentData() == 30
        i = win.res.findData("1920x1080")
        win.res.setCurrentIndex(i)
        win.res.activated.emit(i)
        assert [win.rate.itemData(j) for j in range(win.rate.count())] == [60, 30]
        assert wait_for(lambda: core.status.video_size == (1920, 1080) and core.status.video_fps == 30)
        assert wait_for(lambda: "1920 × 1080 at 30 fps" in win.st["video"].text())
    finally:
        win.close()


def test_aim_dial_drives_gimbal(app):
    from PySide6.QtCore import QPoint
    from linkbot.gui import MainWindow
    cams = []
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: cams.append(FakeCam(i)) or cams[-1],
                   frame_source_factory=FakeFrames, poll_interval=0.02)
    win = MainWindow(core)
    core.start()
    win.resize(1360, 820)
    win.show()
    try:
        d = win.dial
        assert d.width() >= 230 and d.height() >= 230  # the big control
        c = d.rect().center()
        r = min(d.width(), d.height()) / 2
        up = QPoint(c.x(), int(c.y() - r * 0.7))
        QTest.mousePress(d, Qt.LeftButton, pos=up)
        assert wait_for(lambda: ("move", 0, 1, 5) in cams[0].calls)
        QTest.mouseRelease(d, Qt.LeftButton, pos=up)
        assert wait_for(lambda: ("stop",) in cams[0].calls)
        win.pan.setValue(30)
        QTest.qWait(400)
        QTest.mouseClick(d, Qt.LeftButton, pos=c)
        assert wait_for(lambda: cams[0].calls[-1] == ("goto", 0, 0) or ("goto", 0.0, 0.0) == cams[0].calls[-1])
        assert d._hit(QPoint(c.x() - int(r * 0.7), c.y()).toPointF()) == "left"
    finally:
        win.close()


def test_command_bar_sends_to_brain_and_shows_reply(app):
    from linkbot.brain import Brain
    from linkbot.gui import MainWindow
    from tests.test_brain import ScriptedClient, call
    cams = []
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: cams.append(FakeCam(i)) or cams[-1],
                   frame_source_factory=FakeFrames, poll_interval=0.02)
    brain = Brain(core, ScriptedClient([{"tool_calls": [call("center")]}, {"content": "Centred."}]))
    win = MainWindow(core, brain)
    core.start()
    brain.warm_up()
    win.show()
    try:
        assert wait_for(lambda: "ready" in win.brain_state.text())
        win.ask.setFocus()
        QTest.keyClick(win.ask, Qt.Key_Up)  # typing must not move the gimbal
        win.ask.setText("look straight ahead")
        QTest.keyClick(win.ask, Qt.Key_Return)
        assert wait_for(lambda: "Centred." in win.log.toPlainText())
        text = win.log.toPlainText()
        assert "You: look straight ahead" in text and "centred (pan 0°, tilt 0°)" in text
        assert not any(c[0] == "move" for c in cams[0].calls)
    finally:
        win.close()


def test_yes_no_keys_and_buttons(app):
    from linkbot.gui import MainWindow
    cams = []
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: cams.append(FakeCam(i)) or cams[-1],
                   frame_source_factory=FakeFrames, poll_interval=0.02)
    win = MainWindow(core)
    core.start()
    win.show()
    try:
        assert wait_for(lambda: QtWidgets.QApplication.focusWidget() is win)  # not the command bar
        QTest.keyClick(win, Qt.Key_Y)
        assert wait_for(lambda: ("goto", 0.0, -12.0) in cams[0].calls)
        assert wait_for(lambda: "nod (yes)" in win.log.toPlainText())
        win.no_btn.click()
        assert wait_for(lambda: ("goto", -15.0, 0.0) in cams[0].calls)
    finally:
        win.close()


def test_stop_button_and_space_cancel_routines(app):
    from linkbot.gui import MainWindow
    cams = []
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: cams.append(FakeCam(i)) or cams[-1],
                   frame_source_factory=FakeFrames, poll_interval=0.02)
    win = MainWindow(core)
    core.start()
    win.show()
    try:
        fut = core.sweep(-30, 30, pass_s=5, duration=60)
        assert wait_for(lambda: ("goto", -30.0, 0.0) in cams[0].calls)
        win.stop_btn.click()
        assert wait_for(lambda: fut.done()) and fut.result() is False
        fut = core.nod(duration=60)  # nods around wherever the sweep stopped
        assert wait_for(lambda: any(c[0] == "goto" and c[2] == -12.0 for c in cams[0].calls))
        QTest.keyClick(win, Qt.Key_Space)
        assert wait_for(lambda: fut.done()) and fut.result() is False
        assert wait_for(lambda: "(stopped)" in win.log.toPlainText())
    finally:
        win.close()


def test_push_to_talk_sends_transcript_to_brain(app):
    from linkbot.brain import Brain
    from linkbot.gui import MainWindow
    from linkbot.voice import Voice
    from tests.test_brain import ScriptedClient, call
    from tests.test_voice import FakeRecorder, FakeSTT, tone
    cams = []
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: cams.append(FakeCam(i)) or cams[-1],
                   frame_source_factory=FakeFrames, poll_interval=0.02)
    brain = Brain(core, ScriptedClient([{"tool_calls": [call("center")]}, {"content": "Centred."}]))
    rec = FakeRecorder(tone(1.0))
    win = MainWindow(core, brain, Voice(FakeSTT("look straight ahead"), rec))
    core.start()
    win.show()
    try:
        assert rec.opened and win.talk_btn.isEnabled()
        win.talk_btn.pressed.emit()
        assert rec.recording and win.talk_btn.text().startswith("Listening")
        win.talk_btn.released.emit()
        assert wait_for(lambda: "Centred." in win.log.toPlainText())
        assert "You (voice): look straight ahead" in win.log.toPlainText()
        assert win.talk_btn.text() == "Hold to talk"
        QTest.keyPress(win, Qt.Key_V)                       # hold V works the same way
        assert rec.recording
        QTest.keyRelease(win, Qt.Key_V)
        assert not rec.recording
    finally:
        win.close()
    assert not rec.opened


def test_talk_disabled_without_model(app):
    from linkbot.gui import MainWindow
    core = BotCore(0, video=VideoConfig(), lib=object(),
                   camera_factory=lambda i, lib=None: FakeCam(i), frame_source_factory=FakeFrames)
    win = MainWindow(core)
    try:
        assert not win.talk_btn.isEnabled()
    finally:
        win.close()
