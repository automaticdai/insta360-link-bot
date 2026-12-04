"""Qt6 (PySide6) operator console on top of BotCore. Run: python -m linkbot gui

Visual language: a broadcast PTZ console. Graphite panels, a large backlit aiming dial
(amber = the key that is live right now), a red tally only while the camera streams.
"""
from __future__ import annotations

import math
import sys
import threading
import time

from PySide6.QtCore import QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QColor, QFont, QImage, QKeyEvent, QPainter, QPainterPath, QPen, QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSlider, QSpinBox, QSplitter,
    QStyle, QStyleOptionSlider, QVBoxLayout, QWidget,
)

from .camera import Composition, VideoMode
from .core import PAN_LIMITS, TILT_LIMITS, BotCore, Status, VideoConfig

try:  # the brain is optional: the console works without a model
    from .brain import Brain
except ImportError:  # pragma: no cover
    Brain = None

# -- design tokens ------------------------------------------------------------
GRAPHITE = "#22272C"   # panels
CONSOLE = "#2E353B"    # raised controls
SEAM = "#3D464E"       # borders, grooves
INK = "#E8ECEF"        # primary text
DUST = "#94A0AB"       # secondary text
AMBER = "#F0A830"      # the key that is live right now
TALLY = "#E5484D"      # camera is streaming
FONT = "Lato"

def _icon_files() -> tuple[str, str]:
    """Write the two tiny SVG glyphs Qt stylesheets need (they only accept image URLs)."""
    import tempfile
    from pathlib import Path
    d = Path(tempfile.gettempdir()) / "linkbot-ui"
    d.mkdir(exist_ok=True)
    arrow, check = d / "chevron.svg", d / "check.svg"
    arrow.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="6" viewBox="0 0 10 6">'
                     f'<path d="M1 1l4 4 4-4" fill="none" stroke="{DUST}" stroke-width="1.6"/></svg>')
    check.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 14 14">'
                     f'<path d="M3 7.2l2.6 2.6L11 4.4" fill="none" stroke="{GRAPHITE}" stroke-width="2.2"/></svg>')
    return arrow.as_posix(), check.as_posix()


ARROW, CHECK = _icon_files()

STYLE = f"""
QWidget {{ background: {GRAPHITE}; color: {INK}; font-family: "{FONT}"; font-size: 12pt; }}
QMainWindow::separator, QSplitter::handle {{ background: {SEAM}; }}
QSplitter::handle:horizontal {{ width: 1px; }}
QSplitter::handle:vertical {{ height: 1px; }}
QScrollArea {{ border: none; }}
QLabel#section {{ color: {DUST}; font-size: 12pt; font-weight: 600; padding-top: 2px; }}
QLabel#model {{ font-size: 18pt; font-weight: 600; }}
QLabel#meta {{ color: {DUST}; }}
QLabel#value {{ color: {INK}; min-width: 46px; qproperty-alignment: 'AlignRight|AlignVCenter'; }}
QFrame#rule {{ background: {SEAM}; max-height: 1px; min-height: 1px; border: none; }}
QComboBox, QSpinBox, QPushButton {{
    background: {CONSOLE}; border: 1px solid {SEAM}; border-radius: 6px; padding: 4px 10px;
    min-height: 18px;
}}
QComboBox:hover, QSpinBox:hover, QPushButton:hover {{ border-color: {DUST}; }}
QPushButton:pressed {{ background: {AMBER}; color: {GRAPHITE}; border-color: {AMBER}; }}
QComboBox::drop-down {{ border: none; width: 26px; }}
QComboBox::down-arrow {{ image: url("{ARROW}"); width: 10px; height: 6px; }}
QComboBox::down-arrow:disabled {{ image: none; }}
QComboBox QAbstractItemView {{
    background: {CONSOLE}; border: 1px solid {SEAM}; selection-background-color: {SEAM};
    outline: none;
}}
QComboBox:disabled {{ color: {DUST}; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 16px; border: none; }}
QCheckBox {{ spacing: 10px; padding: 3px 0; }}
QCheckBox::indicator {{
    width: 14px; height: 14px; border-radius: 4px; border: 2px solid {DUST}; background: {GRAPHITE};
}}
QCheckBox::indicator:hover {{ border-color: {INK}; }}
QCheckBox::indicator:checked {{ background: {AMBER}; border-color: {AMBER}; image: url("{CHECK}"); }}
QSlider::groove:horizontal {{ height: 4px; background: {SEAM}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: #5B6873; border-radius: 2px; }}
QSlider::handle:horizontal {{
    width: 16px; height: 16px; margin: -6px 0; border-radius: 8px; background: {INK};
}}
QSlider::handle:horizontal:pressed {{ background: {AMBER}; }}
QPlainTextEdit {{
    background: {GRAPHITE}; border: none; color: {DUST}; font-size: 12pt; padding: 4px 8px;
}}
QLineEdit#ask {{
    background: {CONSOLE}; border: 1px solid {SEAM}; border-radius: 8px; padding: 10px 14px;
    font-size: 14pt; selection-background-color: {SEAM};
}}
QLineEdit#ask:focus {{ border-color: {AMBER}; }}
QLineEdit#ask:disabled {{ color: {DUST}; }}
QLabel#brain {{ color: {DUST}; padding: 0 4px; }}
QPushButton#stop {{ padding: 10px 18px; }}
QPushButton#talk {{ padding: 10px 18px; min-width: 150px; }}
QPushButton#talk[live="true"] {{ background: {TALLY}; color: {INK}; border-color: {TALLY}; }}
QPushButton#stop:hover {{ border-color: {TALLY}; color: {TALLY}; }}
QPushButton#stop:pressed {{ background: {TALLY}; color: {INK}; border-color: {TALLY}; }}
QStatusBar {{ background: {CONSOLE}; color: {DUST}; border-top: 1px solid {SEAM}; font-size: 11pt; }}
QStatusBar QLabel {{ background: transparent; color: {DUST}; padding: 2px 10px; }}
QStatusBar::item {{ border: none; }}
QToolTip {{ background: {CONSOLE}; color: {INK}; border: 1px solid {SEAM}; }}
"""

MODES = [VideoMode.NORMAL, VideoMode.TRACKING, VideoMode.GROUP, VideoMode.WHITEBOARD,
         VideoMode.SMART_WHITEBOARD, VideoMode.OVERHEAD, VideoMode.DESKVIEW]
MODE_LABELS = {
    VideoMode.NORMAL: "Normal", VideoMode.TRACKING: "AI tracking", VideoMode.GROUP: "Group framing",
    VideoMode.WHITEBOARD: "Whiteboard", VideoMode.SMART_WHITEBOARD: "Smart whiteboard",
    VideoMode.OVERHEAD: "Overhead", VideoMode.DESKVIEW: "DeskView",
}
FRAMING_LABELS = {Composition.HEAD: "Head", Composition.HALF: "Half body", Composition.FULL: "Full body"}

LABEL_W = 100  # shared label column so controls line up across sections
USER_HOLD_S = 1.5  # after the user touches a slider, ignore status sync for this long


def _size_key(size) -> str:
    """Combo-box key for a (w, h) size. Strings, because QComboBox.findData can't match tuples."""
    return f"{size[0]}x{size[1]}"


# -- widgets ------------------------------------------------------------------
class JumpSlider(QSlider):
    """Clicking the groove jumps the handle to the click and starts a drag (instead of paging)."""

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            st = self.style()
            handle = st.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
            pos = e.position().toPoint()
            if not handle.contains(pos):
                groove = st.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
                span = max(1, groove.width() - handle.width())
                x = pos.x() - groove.x() - handle.width() // 2
                self.setSliderPosition(QStyle.sliderValueFromPosition(
                    self.minimum(), self.maximum(), x, span, opt.upsideDown))
        super().mousePressEvent(e)  # handle is now under the cursor, so this starts a drag


class AimDial(QWidget):
    """Large round pan/tilt control: four wedge keys around a centre key.

    Emits directionPressed(pan, tilt) while a wedge is held, released() when let go,
    centerClicked() for the centre key. set_active() lights wedges driven from the keyboard.
    """

    directionPressed = Signal(int, int)
    released = Signal()
    centerClicked = Signal()

    # wedge name -> (pan, tilt, centre angle in degrees, Qt convention: 0 = right, CCW positive)
    WEDGES = {"up": (0, 1, 90), "left": (-1, 0, 180), "down": (0, -1, 270), "right": (1, 0, 0)}
    INNER = 0.34   # centre key radius as a fraction of the outer radius
    GAP = 5.0      # px gap between keys

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(250, 250)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Hold a wedge (or an arrow key) to move. Centre key returns to 0°, 0°.")
        self._hover: str | None = None
        self._pressed: str | None = None
        self._active: set[str] = set()

    def sizeHint(self) -> QSize:
        return QSize(250, 250)

    # geometry
    def _geom(self) -> tuple[QPointF, float]:
        r = min(self.width(), self.height()) / 2 - 4
        return QPointF(self.width() / 2, self.height() / 2), r

    def _hit(self, p: QPointF) -> str | None:
        c, r = self._geom()
        dx, dy = p.x() - c.x(), c.y() - p.y()
        d = math.hypot(dx, dy)
        if d > r:
            return None
        if d < r * self.INNER:
            return "center"
        ang = math.degrees(math.atan2(dy, dx)) % 360
        return min(self.WEDGES, key=lambda k: abs((ang - self.WEDGES[k][2] + 180) % 360 - 180))

    # state from keyboard
    def set_active(self, names: set[str]) -> None:
        if names != self._active:
            self._active = set(names)
            self.update()

    # mouse
    def mouseMoveEvent(self, e):
        h = self._hit(e.position())
        if h != self._hover:
            self._hover = h
            self.update()

    def leaveEvent(self, _):
        self._hover = None
        self.update()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        self._pressed = self._hit(e.position())
        if self._pressed in self.WEDGES:
            pan, tilt, _ = self.WEDGES[self._pressed]
            self.directionPressed.emit(pan, tilt)
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton or self._pressed is None:
            return
        was, self._pressed = self._pressed, None
        if was in self.WEDGES:
            self.released.emit()
        elif was == "center" and self._hit(e.position()) == "center":
            self.centerClicked.emit()
        self.update()

    # painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        c, r = self._geom()
        ri = r * self.INNER
        lit = self._active | ({self._pressed} if self._pressed else set())

        def fill(name: str) -> QColor:
            if name in lit:
                return QColor(AMBER)
            if name == self._hover:
                return QColor("#3A434A")
            return QColor(CONSOLE)

        outer = QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)
        inner = QRectF(c.x() - ri - self.GAP, c.y() - ri - self.GAP,
                       2 * (ri + self.GAP), 2 * (ri + self.GAP))
        for name, (_, _, mid) in self.WEDGES.items():
            path = QPainterPath()
            path.arcMoveTo(outer, mid - 45)
            path.arcTo(outer, mid - 45, 90)
            path.arcTo(inner, mid + 45, -90)
            path.closeSubpath()
            p.setPen(QPen(QColor(GRAPHITE), self.GAP, Qt.SolidLine, Qt.FlatCap, Qt.MiterJoin))
            p.setBrush(fill(name))
            p.drawPath(path)
            # chevron
            a = math.radians(mid)
            ux, uy = math.cos(a), -math.sin(a)          # outward unit vector (screen coords)
            vx, vy = -uy, ux                            # perpendicular
            m = (r + ri) / 2 + r * 0.02
            tip = QPointF(c.x() + ux * (m + r * 0.09), c.y() + uy * (m + r * 0.09))
            base = QPointF(c.x() + ux * (m - r * 0.06), c.y() + uy * (m - r * 0.06))
            w = r * 0.11
            tri = QPolygonF([tip, QPointF(base.x() + vx * w, base.y() + vy * w),
                             QPointF(base.x() - vx * w, base.y() - vy * w)])
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(GRAPHITE) if name in lit else QColor(INK))
            p.drawPolygon(tri)

        # centre key: a crosshair ring
        p.setPen(Qt.NoPen)
        p.setBrush(fill("center"))
        p.drawEllipse(c, ri, ri)
        ink = QColor(GRAPHITE) if "center" in lit else QColor(DUST)
        p.setPen(QPen(ink, 2))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(c, ri * 0.32, ri * 0.32)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            p.drawLine(QPointF(c.x() + dx * ri * 0.45, c.y() + dy * ri * 0.45),
                       QPointF(c.x() + dx * ri * 0.65, c.y() + dy * ri * 0.65))


class CoreBridge(QObject):
    """Moves core callbacks (from core threads) onto the Qt GUI thread via queued signals."""

    statusChanged = Signal(object)
    frameReady = Signal(QImage)
    event = Signal(str, str)
    brainEvent = Signal(str, object)

    def __init__(self, core: BotCore):
        super().__init__()
        self.core = core
        self._frame_busy = False
        self._unsubs = [
            core.on_status(self.statusChanged.emit),
            core.on_event(self.event.emit),
            core.on_frame(self._on_frame),
        ]

    def _on_frame(self, jpg: bytes, ts: float) -> None:
        if self._frame_busy:  # GUI hasn't painted the last frame yet: drop this one
            return
        img = QImage.fromData(jpg, "JPG")
        if not img.isNull():
            self._frame_busy = True
            self.frameReady.emit(img)

    def frame_consumed(self) -> None:
        self._frame_busy = False

    def close(self) -> None:
        for u in self._unsubs:
            u()


class VideoView(QWidget):
    def __init__(self, bridge: CoreBridge):
        super().__init__()
        self._bridge = bridge
        self._img: QImage | None = None
        self._overlay = "Starting video"
        self.setMinimumSize(480, 270)
        self.setAttribute(Qt.WA_OpaquePaintEvent)

    def mousePressEvent(self, e):
        # clicking the picture returns the keyboard to the camera controls
        self.window().setFocus()
        super().mousePressEvent(e)

    @Slot(QImage)
    def set_frame(self, img: QImage) -> None:
        self._img = img
        self.update()
        self._bridge.frame_consumed()

    def set_overlay(self, text: str) -> None:
        if text != self._overlay:
            self._overlay = text
            self.update()

    def clear(self) -> None:
        self._img = None
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#000000"))
        if self._img is not None:
            iw, ih = self._img.width(), self._img.height()
            s = min(self.width() / iw, self.height() / ih)
            w, h = iw * s, ih * s
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.drawImage(QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h), self._img)
        if not self._overlay:
            return
        f = QFont(FONT)
        f.setPointSizeF(11 if self._img is not None else 14)
        p.setFont(f)
        if self._img is None:  # empty state: say what is happening, centred
            p.setPen(QColor(DUST))
            p.drawText(self.rect(), Qt.AlignCenter, self._overlay)
            return
        fm = p.fontMetrics()
        box = QRectF(12, 12, fm.horizontalAdvance(self._overlay) + 20, fm.height() + 10)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 150))
        p.drawRoundedRect(box, 6, 6)
        p.setPen(QColor(INK))
        p.drawText(box, Qt.AlignCenter, self._overlay)


def _esc(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _rule() -> QFrame:
    f = QFrame()
    f.setObjectName("rule")
    return f


def _section(title: str) -> QLabel:
    lab = QLabel(title)
    lab.setObjectName("section")
    return lab


class MainWindow(QMainWindow):
    voiceText = Signal(str)
    voiceError = Signal(str)

    def __init__(self, core: BotCore, brain=None, voice=None):
        super().__init__()
        self.core = core
        self.brain = brain
        self.voice = voice if brain is not None else None
        self.bridge = CoreBridge(core)
        self.setWindowTitle("linkbot – Insta360 Link")
        self.resize(1440, 900)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setStyleSheet(STYLE)
        self._held: set[int] = set()
        self._last_status = Status()
        self._formats: tuple = ()

        # left: video over a slim log
        self.video = VideoView(self.bridge)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(500)
        self.log.setFocusPolicy(Qt.NoFocus)
        left = QSplitter(Qt.Vertical)
        left.addWidget(self.video)
        bottom = QWidget()
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(12, 10, 12, 4)
        bl.setSpacing(6)
        bl.addLayout(self._build_ask())
        bl.addWidget(self.log, 1)
        left.addWidget(bottom)
        left.setStretchFactor(0, 1)
        left.setSizes([700, 190])

        # right: operator column
        col = QWidget()
        v = QVBoxLayout(col)
        v.setContentsMargins(20, 16, 20, 14)
        v.setSpacing(8)
        v.addLayout(self._build_identity())
        v.addWidget(_rule())
        v.addWidget(_section("Aim"))
        v.addLayout(self._build_aim())
        v.addWidget(_rule())
        v.addWidget(_section("Position"))
        v.addLayout(self._build_position())
        v.addWidget(_rule())
        v.addWidget(_section("Camera"))
        v.addLayout(self._build_camera())
        v.addWidget(_rule())
        v.addWidget(_section("Video"))
        v.addLayout(self._build_video())
        v.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidget(col)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(440)
        scroll.setMaximumWidth(540)

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(scroll)
        split.setStretchFactor(0, 1)
        split.setSizes([940, 500])
        split.setChildrenCollapsible(False)
        self.setCentralWidget(split)
        self._build_statusbar()

        for w in self.findChildren(QWidget):  # keep arrow keys for the gimbal
            if isinstance(w, (QPushButton, QCheckBox, QSlider)):
                w.setFocusPolicy(Qt.NoFocus)

        self.bridge.statusChanged.connect(self.on_status)
        self.bridge.frameReady.connect(self.video.set_frame)
        self.bridge.event.connect(self.on_event)
        self._last_frame = 0.0
        self.bridge.frameReady.connect(lambda _: setattr(self, "_last_frame", time.monotonic()))
        self._watchdog = QTimer(self, interval=500, timeout=self._check_video)
        self._watchdog.start()

    # -- sections ---------------------------------------------------------
    def _build_ask(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.ask = QLineEdit()
        self.ask.setObjectName("ask")
        self.ask.setPlaceholderText(
            "Tell the camera what to do, like \u201cpoint at the door\u201d  (Esc returns to the controls)")
        self.ask.returnPressed.connect(self._send_ask)
        self.brain_state = QLabel()
        self.brain_state.setObjectName("brain")
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("stop")
        self.stop_btn.setToolTip("Stop whatever the camera is doing (Space or Esc)")
        self.stop_btn.clicked.connect(self.stop_all)
        self.talk_btn = QPushButton("Hold to talk")
        self.talk_btn.setObjectName("talk")
        self.talk_btn.setToolTip("Hold while you speak, then let go (or hold V)")
        self.talk_btn.pressed.connect(self._talk_start)
        self.talk_btn.released.connect(self._talk_end)
        self._talk_meter = QTimer(self, interval=100, timeout=self._show_level)
        self.voiceText.connect(self._on_voice_text)
        self.voiceError.connect(self._on_voice_error)
        if self.voice is None:
            self.talk_btn.setEnabled(False)
            self.talk_btn.setToolTip("Voice needs the language model and a microphone")
        else:
            try:
                self.voice.open()  # keep the mic warm so the first word isn't clipped
            except Exception as e:
                self.talk_btn.setEnabled(False)
                self.talk_btn.setToolTip(f"Microphone unavailable: {e}")
        row.addWidget(self.ask, 1)
        row.addWidget(self.talk_btn)
        row.addWidget(self.stop_btn)
        row.addWidget(self.brain_state)
        if self.brain is None:
            self.ask.setEnabled(False)
            self.ask.setPlaceholderText("No language model connected (start with --model)")
        else:
            self.brain_state.setText(f"Loading {self.brain.client.model}")
            self.brain.on_event(self.bridge.brainEvent.emit)
            self.bridge.brainEvent.connect(self.on_brain)
        return row

    def _send_ask(self) -> None:
        text = self.ask.text().strip()
        if not text or self.brain is None:
            return
        self.ask.clear()
        self._log_html(f'<span style="color:{INK}">You: {_esc(text)}</span>')
        self.brain.ask(text)

    # -- push-to-talk -------------------------------------------------------
    def _talk_start(self) -> None:
        if self.voice is None or self.voice.recorder.recording:
            return
        try:
            self.voice.press()
        except Exception as e:
            self._on_voice_error(str(e))
            return
        self.talk_btn.setProperty("live", True)
        self.talk_btn.style().unpolish(self.talk_btn)
        self.talk_btn.style().polish(self.talk_btn)
        self._show_level()
        self._talk_meter.start()

    def _talk_end(self) -> None:
        if self.voice is None or not self.voice.recorder.recording:
            return
        self._talk_meter.stop()
        self.talk_btn.setProperty("live", False)
        self.talk_btn.style().unpolish(self.talk_btn)
        self.talk_btn.style().polish(self.talk_btn)
        self.talk_btn.setText("Hold to talk")
        self.brain_state.setText("Listening back\u2026")
        self.voice.release(self.voiceText.emit, self.voiceError.emit)

    def _show_level(self) -> None:
        lvl = self.voice.recorder.level if self.voice else -120
        bars = max(0, min(5, int((lvl + 60) / 10)))  # -60..-10 dBFS -> 0..5
        self.talk_btn.setText("Listening " + "\u25ae" * bars + "\u25af" * (5 - bars))

    @Slot(str)
    def _on_voice_text(self, text: str) -> None:
        self._log_html(f'<span style="color:{INK}">You (voice): {_esc(text)}</span>')
        if self.brain is not None:
            self.brain.ask(text)

    @Slot(str)
    def _on_voice_error(self, msg: str) -> None:
        self._log_html(f'<span style="color:{DUST}">Voice: {_esc(msg)}</span>')
        model = self.brain.client.model if self.brain else ""
        self.brain_state.setText(f"{model} ready" if self.brain and not self.brain.busy else "")

    def stop_all(self) -> None:
        """Stop motion, any running gesture or sweep, and the model's current instruction."""
        self._held.clear()
        self.dial.set_active(set())
        self.core.stop_motion()
        if self.brain is not None and self.brain.busy:
            self.brain.interrupt()
        # stop_routine joins the routine thread; keep that off the UI thread
        threading.Thread(target=self.core.stop_routine, daemon=True).start()
        self.setFocus()

    def _log_html(self, html: str) -> None:
        self.log.appendHtml(f'<span style="color:{DUST}">{time.strftime("%H:%M:%S")}</span>&nbsp;&nbsp;{html}')

    @Slot(str, object)
    def on_brain(self, kind: str, payload) -> None:
        model = self.brain.client.model if self.brain else ""
        if kind == "ready":
            self.brain_state.setText(f"{model} ready")
        elif kind == "thinking":
            self.brain_state.setText("Thinking")
        elif kind == "action":
            self._log_html(f'<span style="color:{DUST}">&nbsp;&nbsp;\u21b3 {_esc(payload)}</span>')
            self.brain_state.setText("Working \u00b7 Esc stops")
        elif kind == "note":
            self._log_html(f'<span style="color:{AMBER}">{_esc(model)}:</span> '
                           f'<span style="color:{INK}">{_esc(payload)}</span>')
            self.brain_state.setText("Watching \u00b7 Esc stops")
        elif kind == "reply":
            self._log_html(f'<span style="color:{AMBER}">{_esc(model)}:</span> '
                           f'<span style="color:{INK}">{_esc(payload.reply)}</span>'
                           f'<span style="color:{DUST}">&nbsp;&nbsp;({payload.seconds:.1f} s)</span>')
            self.brain_state.setText(f"{model} ready")
        elif kind == "error":
            self._log_html(f'<span style="color:{TALLY}">{_esc(payload.error)}</span>')
            self.brain_state.setText("Model unavailable")

    def _build_identity(self) -> QVBoxLayout:
        box = QVBoxLayout()
        box.setSpacing(2)
        top = QHBoxLayout()
        self.st = {}
        self.st["model"] = QLabel("Looking for camera")
        self.st["model"].setObjectName("model")
        self.tally = QLabel()
        self.tally.setFixedSize(12, 12)
        self.tally.setToolTip("Red while the camera is streaming (gimbal awake)")
        self.st["link"] = QLabel("Not connected")
        self.st["link"].setObjectName("meta")
        top.addWidget(self.st["model"])
        top.addStretch(1)
        top.addWidget(self.tally)
        top.addWidget(self.st["link"])
        box.addLayout(top)
        meta = QHBoxLayout()
        self.st["serial"] = QLabel("")
        self.st["firmware"] = QLabel("")
        for k in ("serial", "firmware"):
            self.st[k].setObjectName("meta")
            self.st[k].setTextInteractionFlags(Qt.TextSelectableByMouse)
        meta.addWidget(self.st["serial"])
        meta.addSpacing(14)
        meta.addWidget(self.st["firmware"])
        meta.addStretch(1)
        box.addLayout(meta)
        self._set_tally(False)
        return box

    def _set_tally(self, on: bool) -> None:
        self.tally.setStyleSheet(
            f"background: {TALLY if on else SEAM}; border-radius: 6px;")

    def _build_aim(self) -> QVBoxLayout:
        box = QVBoxLayout()
        self.dial = AimDial()
        self.dial.directionPressed.connect(lambda p, t: self.core.move(p, t, self.speed.value()))
        self.dial.released.connect(self.core.stop_motion)
        self.dial.centerClicked.connect(self._center)
        box.addWidget(self.dial, 0, Qt.AlignHCenter)
        heads = QHBoxLayout()
        self.yes_btn = QPushButton("Nod yes")
        self.no_btn = QPushButton("Shake no")
        self.yes_btn.setToolTip("Nod like a head saying yes (Y)")
        self.no_btn.setToolTip("Shake like a head saying no (N)")
        self.yes_btn.clicked.connect(lambda: self.core.nod())
        self.no_btn.clicked.connect(lambda: self.core.shake())
        self.reset_btn = QPushButton("Reset")
        self.reset_btn.setToolTip("Straight ahead, zoom 1x, tracking off (R)")
        self.reset_btn.clicked.connect(self._reset)
        heads.addWidget(self.yes_btn)
        heads.addWidget(self.no_btn)
        heads.addWidget(self.reset_btn)
        box.addLayout(heads)
        row = QHBoxLayout()
        row.setSpacing(12)
        speed_lbl = QLabel("Speed")
        speed_lbl.setFixedWidth(LABEL_W)
        row.addWidget(speed_lbl)
        self.speed = JumpSlider(Qt.Horizontal)
        self.speed.setRange(1, 10)
        self.speed.setValue(5)
        self.speed.setToolTip("Gimbal speed while a direction is held")
        speed_val = QLabel("5")
        speed_val.setObjectName("value")
        self.speed.valueChanged.connect(lambda v: speed_val.setText(str(v)))
        row.addWidget(self.speed, 1)
        row.addWidget(speed_val)
        box.addLayout(row)
        return box

    def _build_position(self) -> QGridLayout:
        g = QGridLayout()
        g.setHorizontalSpacing(12)
        g.setVerticalSpacing(6)
        self.pan = self._slider(*PAN_LIMITS, commit=self._goto_sliders)
        self.tilt = self._slider(*TILT_LIMITS, commit=self._goto_sliders)
        self.zoom = self._slider(100, 400, commit=lambda: self.core.set_zoom(self.zoom.value()))
        self.pan_lbl, self.tilt_lbl, self.zoom_lbl = QLabel("0°"), QLabel("0°"), QLabel("1.0×")
        rows = [("Pan", self.pan, self.pan_lbl, lambda v: f"{v}°"),
                ("Tilt", self.tilt, self.tilt_lbl, lambda v: f"{v}°"),
                ("Zoom", self.zoom, self.zoom_lbl, lambda v: f"{v / 100:.1f}×")]
        for i, (name, s, lbl, fmt) in enumerate(rows):
            lbl.setObjectName("value")
            s.valueChanged.connect(lambda val, l=lbl, f=fmt: l.setText(f(val)))
            g.addWidget(QLabel(name), i, 0)
            g.addWidget(s, i, 1)
            g.addWidget(lbl, i, 2)
        g.setColumnStretch(1, 1)
        g.setColumnMinimumWidth(0, LABEL_W)
        return g

    def _build_camera(self) -> QGridLayout:
        g = QGridLayout()
        g.setHorizontalSpacing(12)
        g.setVerticalSpacing(8)
        self.mode = QComboBox()
        for m in MODES:
            self.mode.addItem(MODE_LABELS[m], m)
        self.mode.activated.connect(lambda i: self.core.set_mode(self.mode.itemData(i)))
        self.framing = QComboBox()
        for c in Composition:
            self.framing.addItem(FRAMING_LABELS.get(c, c.name.title()), c)
        self.framing.activated.connect(lambda i: self.core.set_composition(self.framing.itemData(i)))
        self.framing.setToolTip("How tightly AI tracking frames you")
        self.tracking = QCheckBox("AI tracking")
        self.tracking.clicked.connect(self.core.set_tracking)
        self.privacy = QCheckBox("Privacy")
        self.privacy.setToolTip("Point the camera down and stop the picture")
        self.privacy.clicked.connect(self.core.set_privacy)
        self.preset = QSpinBox(minimum=0, maximum=15, value=1)
        go = QPushButton("Go to preset")
        go.clicked.connect(lambda: self.core.goto_preset(self.preset.value()))
        g.addWidget(QLabel("Mode"), 0, 0)
        g.addWidget(self.mode, 0, 1, 1, 2)
        g.addWidget(QLabel("Framing"), 1, 0)
        g.addWidget(self.framing, 1, 1, 1, 2)
        toggles = QHBoxLayout()
        toggles.addWidget(self.tracking)
        toggles.addSpacing(18)
        toggles.addWidget(self.privacy)
        toggles.addStretch(1)
        g.addLayout(toggles, 2, 1, 1, 2)
        g.addWidget(QLabel("Preset"), 3, 0)
        g.addWidget(self.preset, 3, 1)
        g.addWidget(go, 3, 2)
        g.setColumnStretch(1, 1)
        g.setColumnMinimumWidth(0, LABEL_W)
        g.setColumnStretch(2, 1)
        for w in (self.mode, self.framing, self.preset):
            w.setFocusPolicy(Qt.ClickFocus)
        return g

    def _build_video(self) -> QGridLayout:
        g = QGridLayout()
        g.setHorizontalSpacing(12)
        g.setVerticalSpacing(8)
        self.res = QComboBox()
        self.rate = QComboBox()
        self.res.setToolTip("Capture resolution. Changing it restarts the stream for a second.")
        self.res.activated.connect(self._on_res_chosen)
        self.rate.activated.connect(lambda _: self._apply_video())
        for w in (self.res, self.rate):
            w.setFocusPolicy(Qt.ClickFocus)
            w.setEnabled(False)
        g.addWidget(QLabel("Resolution"), 0, 0)
        g.addWidget(self.res, 0, 1)
        g.addWidget(QLabel("Frame rate"), 1, 0)
        g.addWidget(self.rate, 1, 1)
        g.setColumnStretch(1, 1)
        g.setColumnMinimumWidth(0, LABEL_W)
        return g

    def _build_statusbar(self) -> None:
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        for key in ("video", "position", "zoom", "mode", "temps"):
            self.st[key] = QLabel("")
            sb.addPermanentWidget(self.st[key]) if key == "temps" else sb.addWidget(self.st[key])

    def _slider(self, lo: float, hi: float, commit) -> QSlider:
        """Slider that sends `commit()` on drag release, groove click, or (debounced) wheel."""
        s = JumpSlider(Qt.Horizontal)
        s.setRange(int(lo), int(hi))
        s.setFocusPolicy(Qt.NoFocus)
        s._touched = 0.0
        debounce = QTimer(s, singleShot=True, interval=250, timeout=commit)

        def touched(*_):
            s._touched = time.monotonic()

        s.sliderPressed.connect(touched)
        s.sliderReleased.connect(lambda: (touched(), debounce.stop(), commit()))

        def changed(_):
            touched()
            if not s.isSliderDown():  # wheel / page step: commit after a short pause
                debounce.start()
        s.valueChanged.connect(changed)
        return s

    @staticmethod
    def _user_holds(s: QSlider) -> bool:
        return s.isSliderDown() or time.monotonic() - s._touched < USER_HOLD_S

    # -- video format -----------------------------------------------------
    def _populate_formats(self, formats: tuple, size: tuple, fps: int) -> None:
        self._formats = formats
        self.res.clear()
        for w, h in dict.fromkeys((f[0], f[1]) for f in formats):
            label = "4K" if (w, h) == (3840, 2160) else f"{h}p" if w * 9 == h * 16 else \
                "4:3" if w * 3 == h * 4 else f"{w}:{h}"
            self.res.addItem(f"{w} × {h}   {label}", _size_key((w, h)))
        self._select(self.res, _size_key(size))
        self._fill_rates(_size_key(size), fps)
        for w in (self.res, self.rate):
            w.setEnabled(bool(formats))

    def _fill_rates(self, size: str, prefer: int) -> None:
        self.rate.clear()
        rates = sorted({f[2] for f in self._formats if _size_key(f[:2]) == size}, reverse=True)
        for r in rates:
            self.rate.addItem(f"{r} fps", r)
        if not self._select(self.rate, prefer) and rates:
            self._select(self.rate, next((r for r in rates if r <= prefer), rates[-1]))

    @staticmethod
    def _select(combo: QComboBox, data) -> bool:
        i = combo.findData(data)
        if i >= 0:
            combo.setCurrentIndex(i)
        return i >= 0

    def _on_res_chosen(self, i: int) -> None:
        self._fill_rates(self.res.itemData(i), self.rate.currentData() or 30)
        self._apply_video()

    def _apply_video(self) -> None:
        key, fps = self.res.currentData(), self.rate.currentData()
        st = self._last_status
        if not key or not fps or (_size_key(st.video_size), st.video_fps) == (key, fps):
            return
        w, h = (int(x) for x in key.split("x"))
        self.video.clear()
        self.video.set_overlay(f"Switching to {w} × {h} at {fps} fps")
        self.core.set_video(w, h, fps)

    # -- actions ----------------------------------------------------------
    def _goto_sliders(self) -> None:
        self.core.goto(self.pan.value(), self.tilt.value())

    def _reset(self) -> None:
        self._center_sliders()
        self.core.reset()

    def _center(self) -> None:
        self.core.center()
        self._center_sliders()

    def _center_sliders(self) -> None:
        for s in (self.pan, self.tilt):
            s.blockSignals(True)
            s.setValue(0)
            s.blockSignals(False)
        self.pan_lbl.setText("0°")
        self.tilt_lbl.setText("0°")

    # -- updates from core --------------------------------------------------
    @Slot(object)
    def on_status(self, st: Status) -> None:
        self._last_status = st
        t = self.st
        t["model"].setText(st.model or "Looking for camera")
        t["serial"].setText(f"Serial {st.serial}" if st.serial else "")
        t["firmware"].setText(f"Firmware {st.firmware}" if st.firmware else "")
        if not st.connected:
            t["link"].setText("Not connected")
        else:
            t["link"].setText("Streaming" if st.streaming else "Parked")
        self._set_tally(st.connected and st.streaming)
        w, h = st.video_size
        t["video"].setText(f"{w} × {h} at {st.video_fps} fps, receiving {st.fps:.1f}" if w and
                           st.video == "running" else f"Video {st.video}")
        t["position"].setText(f"Pan {st.pan:.1f}°   Tilt {st.tilt:.1f}°")
        t["zoom"].setText(f"Zoom {st.zoom / 100:.1f}×")
        mode = next((MODE_LABELS[m] for m in MODES if m.name.lower() == st.mode), st.mode)
        t["mode"].setText(f"Mode {mode}")
        t["temps"].setText(f"CPU {st.cpu_temp} °C   Sensor {st.sensor_temp} °C" if st.cpu_temp else "")

        for slider, val in ((self.pan, st.target_pan), (self.tilt, st.target_tilt), (self.zoom, st.zoom)):
            if not self._user_holds(slider):
                slider.blockSignals(True)
                slider.setValue(round(val))
                slider.blockSignals(False)
        self.pan_lbl.setText(f"{self.pan.value()}°")
        self.tilt_lbl.setText(f"{self.tilt.value()}°")
        self.zoom_lbl.setText(f"{self.zoom.value() / 100:.1f}×")

        if not self.mode.view().isVisible():
            self._select(self.mode, next((m for m in MODES if m.name.lower() == st.mode), None))
        self.tracking.setChecked(st.mode == "tracking")
        if not self.framing.view().isVisible():
            self._select(self.framing, next((c for c in Composition if c.name.lower() == st.composition), None))
        self.privacy.setChecked(st.privacy)

        if st.formats and st.formats != self._formats:
            self._populate_formats(st.formats, st.video_size, st.video_fps)
        elif not (self.res.view().isVisible() or self.rate.view().isVisible()):
            if self.res.currentData() != _size_key(st.video_size):
                self._select(self.res, _size_key(st.video_size))
                self._fill_rates(_size_key(st.video_size), st.video_fps)
            self._select(self.rate, st.video_fps)

    @Slot(str, str)
    def on_event(self, level: str, msg: str) -> None:
        self.log.appendPlainText(f"{time.strftime('%H:%M:%S')}  {msg}")

    def _check_video(self) -> None:
        st = self._last_status
        if time.monotonic() - self._last_frame > 2.0:
            self.video.clear()
            if st.video.startswith("error"):
                self.video.set_overlay("No picture. Another app may be using the camera; retrying.")
            elif not st.connected:
                self.video.set_overlay("Connecting to the camera")
            else:
                self.video.set_overlay("Waiting for the first frame")
        else:
            w, h = st.video_size
            self.video.set_overlay(f"{w} × {h}   {st.fps:.0f} fps")

    # -- keyboard: hold arrows to move --------------------------------------
    KEYS = {Qt.Key_Left: (-1, 0), Qt.Key_Right: (1, 0), Qt.Key_Up: (0, 1), Qt.Key_Down: (0, -1)}
    KEY_WEDGE = {Qt.Key_Left: "left", Qt.Key_Right: "right", Qt.Key_Up: "up", Qt.Key_Down: "down"}

    def _apply_held(self) -> None:
        self.dial.set_active({self.KEY_WEDGE[k] for k in self._held})
        pan = sum(self.KEYS[k][0] for k in self._held)
        tilt = sum(self.KEYS[k][1] for k in self._held)
        if pan or tilt:
            self.core.move(pan, tilt, self.speed.value())
        else:
            self.core.stop_motion()

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if self.focusWidget() is self.ask:  # typing: keys belong to the command bar
            if e.key() == Qt.Key_Escape:
                self.ask.clearFocus()
                self.setFocus()
            return
        if e.isAutoRepeat():
            return
        k = e.key()
        if k in self.KEYS:
            self._held.add(k)
            self._apply_held()
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            self.core.zoom_by(20)
        elif k == Qt.Key_Minus:
            self.core.zoom_by(-20)
        elif k == Qt.Key_C:
            self.dial.set_active({"center"})
            QTimer.singleShot(150, lambda: self.dial.set_active(set()))
            self._center()
        elif k == Qt.Key_R:
            self._reset()
        elif k == Qt.Key_V:
            self._talk_start()
        elif k == Qt.Key_T:
            self.core.set_tracking(self._last_status.mode != "tracking")
        elif k == Qt.Key_Y:
            self.core.nod()
        elif k == Qt.Key_N:
            self.core.shake()
        elif k in (Qt.Key_Space, Qt.Key_Escape):
            self.stop_all()
        else:
            super().keyPressEvent(e)

    def keyReleaseEvent(self, e: QKeyEvent) -> None:
        if e.isAutoRepeat() or self.focusWidget() is self.ask:
            return
        if e.key() == Qt.Key_V:
            self._talk_end()
        elif e.key() in self._held:
            self._held.discard(e.key())
            self._apply_held()
        else:
            super().keyReleaseEvent(e)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        # Start with the keyboard on the camera controls (arrows, Y/N), not the command bar.
        QTimer.singleShot(0, self.setFocus)

    def closeEvent(self, e) -> None:
        if self.voice is not None:
            self.voice.close()
        if self.brain is not None:
            self.brain.close()
        self._watchdog.stop()
        self.bridge.close()
        self.core.stop()
        super().closeEvent(e)


def run(index: int = 0, video: VideoConfig | None = None, argv=None,
        model: str | None = None, mic: str | None = None) -> int:
    """model: Ollama model name for the brain (e.g. "gemma4:12b"); None disables it.
    mic: ALSA capture device for push-to-talk ("" disables; None = the camera's own mic)."""
    app = QApplication.instance() or QApplication(argv or sys.argv[:1])
    core = BotCore(index, video=video)
    brain = None
    if model and Brain is not None:
        from .brain import OllamaClient
        brain = Brain(core, OllamaClient(model=model))
    voice = None
    if brain is not None and mic != "":
        from .voice import Recorder, Voice
        voice = Voice(brain.client, Recorder(mic or None))
    win = MainWindow(core, brain, voice)  # subscribe before start so the first status/events are shown
    core.start()
    if brain is not None:
        brain.warm_up()  # loads the model in the background; first load can take a minute
    win.show()
    return app.exec()
