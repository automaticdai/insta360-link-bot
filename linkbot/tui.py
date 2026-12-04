"""Terminal UI on top of BotCore (stdlib curses). Run: python -m linkbot tui"""
from __future__ import annotations

import collections
import curses
import time

from .camera import Composition, VideoMode
from .core import BotCore, Status, VideoConfig

MODES = [VideoMode.NORMAL, VideoMode.TRACKING, VideoMode.GROUP, VideoMode.WHITEBOARD,
         VideoMode.OVERHEAD, VideoMode.DESKVIEW]
STEPS = [1.0, 5.0, 15.0, 45.0]

HELP = [
    ("arrows / hjkl", "pan & tilt by step"),
    ("[ ]", "smaller / larger step"),
    ("+ -", "zoom in / out"),
    ("c", "center"),
    ("x", "reset (center, zoom 1x)"),
    ("t", "toggle AI tracking"),
    ("m", "cycle mode"),
    ("f", "cycle framing"),
    ("p", "toggle privacy"),
    ("r", "cycle resolution"),
    ("y n", "nod yes / shake no"),
    ("space s", "stop everything"),
    ("a", "ask the model"),
    ("v", "talk: press, speak, press again"),
    ("1-9", "go to preset"),
    ("q", "quit"),
]


class Controller:
    """Maps keys to core commands. Kept free of curses so it can be unit-tested."""

    def __init__(self, core: BotCore, brain=None):
        self.core = core
        self.brain = brain
        self.step_i = 1

    @property
    def step(self) -> float:
        return STEPS[self.step_i]

    def handle(self, key: int | str) -> bool:
        """Returns False when the user asked to quit."""
        k = key if isinstance(key, str) else {
            curses.KEY_LEFT: "left", curses.KEY_RIGHT: "right",
            curses.KEY_UP: "up", curses.KEY_DOWN: "down",
        }.get(key, chr(key) if 0 <= key < 256 else "")
        c, s = self.core, self.step
        st = c.status
        if k in ("q", "Q"):
            return False
        if k in ("left", "h"):
            c.step(dpan=-s)
        elif k in ("right", "l"):
            c.step(dpan=s)
        elif k in ("up", "k"):
            c.step(dtilt=s)
        elif k in ("down", "j"):
            c.step(dtilt=-s)
        elif k == "[":
            self.step_i = max(0, self.step_i - 1)
        elif k == "]":
            self.step_i = min(len(STEPS) - 1, self.step_i + 1)
        elif k in ("+", "="):
            c.zoom_by(20)
        elif k in ("-", "_"):
            c.zoom_by(-20)
        elif k == "c":
            c.center()
        elif k == "x":
            c.reset()
        elif k == "t":
            c.set_tracking(st.mode != "tracking")
        elif k == "m":
            names = [m.name.lower() for m in MODES]
            i = names.index(st.mode) if st.mode in names else -1
            c.set_mode(MODES[(i + 1) % len(MODES)])
        elif k == "f":
            styles = list(Composition)
            names = [x.name.lower() for x in styles]
            i = names.index(st.composition) if st.composition in names else -1
            c.set_composition(styles[(i + 1) % len(styles)])
        elif k == "p":
            c.set_privacy(not st.privacy)
        elif k == "y":
            c.nod()
        elif k == "n":
            c.shake()
        elif k in (" ", "s"):
            c.stop_motion()
            if self.brain is not None and self.brain.busy:
                self.brain.interrupt()
            c.stop_routine()
        elif k == "r":
            sizes = list(dict.fromkeys((f[0], f[1]) for f in st.formats))
            if sizes:
                cur = tuple(st.video_size)
                nxt = sizes[(sizes.index(cur) + 1) % len(sizes)] if cur in sizes else sizes[0]
                rates = sorted({f[2] for f in st.formats if (f[0], f[1]) == nxt}, reverse=True)
                fps = st.video_fps if st.video_fps in rates else next((r for r in rates if r <= 30), rates[-1])
                c.set_video(nxt[0], nxt[1], fps)
        elif k.isdigit() and k != "0":
            c.goto_preset(int(k))
        return True


def _status_lines(st: Status, step: float) -> list[tuple[str, str]]:
    return [
        ("camera", f"{st.model or '?'}  serial {st.serial or '?'}  fw {st.firmware or '?'}"),
        ("link", ("connected" if st.connected else "disconnected")
         + ("  · streaming (gimbal awake)" if st.streaming else "  · not streaming (gimbal parked)")),
        ("video", f"{st.video_size[0]}x{st.video_size[1]} @ {st.video_fps}   {st.video}  {st.fps:4.1f} fps"),
        ("position", f"pan {st.pan:7.1f}°  tilt {st.tilt:6.1f}°   target {st.target_pan:6.1f}° / {st.target_tilt:5.1f}°"),
        ("zoom", f"{st.zoom}  ({st.zoom / 100:.1f}x, range {st.zoom_range[0]}-{st.zoom_range[1]})"),
        ("mode", f"{st.mode}   framing {st.composition or '-'}   privacy {'ON' if st.privacy else 'off'}"),
        ("temps", f"cpu {st.cpu_temp}°C  sensor {st.sensor_temp}°C" if st.cpu_temp else "-"),
        ("step", f"{step:g}°"),
    ]


def _draw(scr, st: Status, step: float, events) -> None:
    scr.erase()
    h, w = scr.getmaxyx()

    def put(y, x, text, attr=0):
        if 0 <= y < h and x < w:
            scr.addnstr(y, x, text, max(0, w - x - 1), attr)

    put(0, 0, " linkbot · Insta360 Link ", curses.A_REVERSE | curses.A_BOLD)
    y = 2
    for label, value in _status_lines(st, step):
        put(y, 1, f"{label:>9}", curses.A_BOLD)
        put(y, 12, value)
        y += 1
    y += 1
    put(y, 1, "keys", curses.A_BOLD)
    for i, (k, d) in enumerate(HELP):
        put(y + 1 + i // 2, 3 + (i % 2) * 38, f"{k:>13}  {d}")
    y += 2 + (len(HELP) + 1) // 2
    put(y, 1, "log", curses.A_BOLD)
    for i, (lvl, msg) in enumerate(list(events)[-max(1, h - y - 2):]):
        put(y + 1 + i, 3, msg, curses.A_BOLD if lvl in ("error", "warning") else curses.A_DIM)
    scr.refresh()


def _prompt(scr, label: str) -> str:
    """Read a line at the bottom of the screen (Enter to send, Esc to cancel)."""
    h, w = scr.getmaxyx()
    buf = ""
    scr.timeout(-1)
    curses.curs_set(1)
    try:
        while True:
            line = f"{label}{buf}"[-(w - 2):]
            scr.move(h - 1, 0)
            scr.clrtoeol()
            scr.addnstr(h - 1, 1, line, w - 2, curses.A_BOLD)
            scr.refresh()
            ch = scr.get_wch()
            if ch in ("\n", "\r", curses.KEY_ENTER):
                return buf.strip()
            if ch == "\x1b":
                return ""
            if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                buf = buf[:-1]
            elif isinstance(ch, str) and ch.isprintable():
                buf += ch
    finally:
        curses.curs_set(0)
        scr.timeout(100)


def run(index: int = 0, video: VideoConfig | None = None, model: str | None = None,
        mic: str | None = None) -> int:
    events: collections.deque = collections.deque(maxlen=50)

    def log(level: str, msg: str) -> None:
        events.append((level, f"{time.strftime('%H:%M:%S')} {msg}"))

    def main(scr) -> int:
        curses.curs_set(0)
        scr.timeout(100)
        scr.keypad(True)
        core = BotCore(index, video=video)
        core.on_event(log)
        _draw(scr, core.status, STEPS[1], events)
        core.start()
        brain = voice = None
        if model:
            from .brain import Brain, OllamaClient
            brain = Brain(core, OllamaClient(model=model))

            def on_brain(kind, p):
                if kind == "action":
                    log("info", f"  -> {p}")
                elif kind == "note":
                    log("info", f"{model}: {p}")
                elif kind == "reply":
                    log("info", f"{model}: {p.reply} ({p.seconds:.1f}s)")
                elif kind == "error":
                    log("error", f"{model}: {p.error}")
                elif kind == "ready":
                    log("info", f"{model} ready. Press a to give an instruction.")
            brain.on_event(on_brain)
            if mic != "":
                from .voice import Recorder, Voice
                voice = Voice(brain.client, Recorder(mic or None))
                try:
                    voice.open()
                except Exception as e:
                    log("warning", f"microphone unavailable: {e}")
                    voice = None
            log("info", f"loading {model}...")
            brain.warm_up()
        ctl = Controller(core, brain)
        try:
            while True:
                key = scr.getch()
                if key == curses.KEY_RESIZE:
                    pass
                elif key == ord("v") and voice is not None:
                    if not voice.recorder.recording:
                        voice.press()
                        log("info", "Listening... press v again when done")
                    else:
                        def heard(text):
                            log("info", f"You (voice): {text}")
                            brain.ask(text)
                        voice.release(heard, lambda m: log("warning", f"voice: {m}"))
                elif key == ord("a") and brain is not None:
                    text = _prompt(scr, "Instruction: ")
                    if text:
                        log("info", f"You: {text}")
                        brain.ask(text)
                elif key != -1 and not ctl.handle(key):
                    break
                _draw(scr, core.status, ctl.step, events)
        finally:
            if voice is not None:
                voice.close()
            if brain is not None:
                brain.close()
            core.stop()
        return 0

    return curses.wrapper(main)
