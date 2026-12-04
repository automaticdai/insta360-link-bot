"""Brain: a local vision-language model (Gemma via Ollama) that turns instructions into camera actions.

    instruction (text now, voice later) ─┐
    current camera frame ────────────────┼─> Gemma (tool calling) ─> BotCore commands
    current status (pan/tilt/zoom/mode) ─┘            │
                                   look tool: fresh frame after moving <┘

The model sees the live frame and calls tools. The key aiming tool is `look_at(x, y)`: the model
says where in the image to centre and code converts that to angles using the camera's field of
view and zoom, which is far more reliable than asking a language model for angle arithmetic.
After acting it can call `look` to get a new frame and correct itself.

Configure with env vars LINKBOT_LLM_HOST (default http://127.0.0.1:11434) and
LINKBOT_LLM_MODEL (default gemma4:12b). Uses only the standard library.
"""
from __future__ import annotations

import base64
import concurrent.futures as cf
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

from .camera import Composition, VideoMode
from .core import PAN_LIMITS, TILT_LIMITS, BotCore, clamp

log = logging.getLogger("linkbot.brain")

DEFAULT_HOST = os.environ.get("LINKBOT_LLM_HOST", "http://127.0.0.1:11434")
DEFAULT_MODEL = os.environ.get("LINKBOT_LLM_MODEL", "gemma4:12b")

# Approximate field of view at 1x zoom for a 16:9 frame. The `look` tool lets the model
# correct residual error, so these only need to be roughly right.
HFOV_DEG = 72.0
VFOV_DEG = 42.0

MODES = {"normal": VideoMode.NORMAL, "tracking": VideoMode.TRACKING, "group": VideoMode.GROUP,
         "whiteboard": VideoMode.WHITEBOARD, "overhead": VideoMode.OVERHEAD,
         "deskview": VideoMode.DESKVIEW}
FRAMINGS = {"head": Composition.HEAD, "half": Composition.HALF, "full": Composition.FULL}

SYSTEM_PROMPT = """You are the operator of a robotic pan/tilt/zoom webcam (Insta360 Link 2).
You receive the person's instruction, the camera's current state, and the current camera image.
Act by calling tools; do not describe tool calls in text.

Conventions: angles in degrees, +pan turns right, +tilt looks up. Pan range -145..145,
tilt range -45..90. Zoom 1.0 (wide) to 4.0. Image coordinates for look_at are fractions:
x=0 left edge, x=1 right edge, y=0 top, y=1 bottom; (0.5, 0.5) is the current centre.

Guidance:
- To point at something visible in the image, use look_at with its position in the image.
- To search for something not visible, use turn (relative degrees), then look.
- After moving to frame something specific, call look once to check, and correct if needed.
- "reset": call reset (straight ahead, zoom back to 1x, tracking off).
- "focus on X" / "focus": call focus with X's position in the image. It centres X and zooms in
  a little (default 1.5x the current zoom). Use zoom instead only when a specific zoom is asked.
  Turning away from a focused object zooms back out to 1x automatically.
  If X is not in the image, do not guess: turn to search for it, or say you can't see it.
- To follow a person continuously, use set_tracking(true) instead of repeated moves.
- If the instruction is a question about the scene, just answer it; no tools needed.
- You have a head: when someone asks you a yes/no question, also answer with nod_yes or
  shake_no. Nod to acknowledge a greeting or a request you will do.
- Repetition and timing: for "N times" pass times=N; for "for N seconds/minutes" pass
  seconds (or total_seconds). For "until I say stop" / "keep doing it", pass until_stopped=true.
- Multi-step instructions ("do A, then B, then C"): do the steps in order, one after another.
  You get a fresh image after moving; then continue with the next step. Only reply once every
  step is done. Use wait for pauses. Tools that take time finish before the next one starts.
- Several things one after another ("look at each black object", "show me every chair"):
  use visit with ALL of them from the current image (each with a short label), in a sensible
  order (e.g. left to right). If none or few are visible, turn or sweep to search first.
- Ongoing tasks that need watching ("follow the ball until I say stop", "tell me when someone
  comes in", "keep the cup in the middle"): act once, then call keep_going. You then get a new
  image every few seconds and continue the task; reply with an empty message if nothing needs
  saying. Call finish when the task is complete. The person ends it by saying stop.
When done, reply with one short, plain sentence saying what you did or saw."""


def _fn(name: str, desc: str, props: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props or {}, "required": required or []}}}


TOOLS = [
    _fn("look_at", "Centre the camera on a point in the CURRENT image.",
        {"x": {"type": "number", "description": "0 = left edge, 1 = right edge"},
         "y": {"type": "number", "description": "0 = top edge, 1 = bottom edge"}}, ["x", "y"]),
    _fn("turn", "Turn relative to the current direction, in degrees (+pan right, +tilt up).",
        {"pan": {"type": "number"}, "tilt": {"type": "number"}}),
    _fn("aim", "Point at absolute angles in degrees. (0, 0) is straight ahead.",
        {"pan": {"type": "number"}, "tilt": {"type": "number"}}, ["pan", "tilt"]),
    _fn("center", "Point straight ahead (pan 0, tilt 0)."),
    _fn("zoom", "Set the zoom factor.",
        {"factor": {"type": "number", "description": "1.0 (wide) to 4.0"}}, ["factor"]),
    _fn("reset", "Reset the camera to its home pose: straight ahead (pan 0, tilt 0), zoom 1x, "
        "AI tracking off. Use for 'reset', 'go back to normal', 'start over'."),
    _fn("focus", "Focus on something visible in the CURRENT image: centre on it and zoom in "
        "slightly. Use for 'focus on X'.",
        {"x": {"type": "number", "description": "object's position, 0 = left edge, 1 = right edge"},
         "y": {"type": "number", "description": "object's position, 0 = top edge, 1 = bottom edge"},
         "amount": {"type": "number",
                    "description": "zoom multiplier relative to the current zoom, default 1.5 (1.1-3)"}},
        ["x", "y"]),
    _fn("set_tracking", "Turn AI person tracking on or off (camera follows a person by itself).",
        {"on": {"type": "boolean"}}, ["on"]),
    _fn("set_framing", "How tightly tracking frames the person.",
        {"style": {"type": "string", "enum": list(FRAMINGS)}}, ["style"]),
    _fn("set_mode", "Switch camera mode.",
        {"mode": {"type": "string", "enum": list(MODES)}}, ["mode"]),
    _fn("set_privacy", "Privacy: point the camera down and stop the picture.",
        {"on": {"type": "boolean"}}, ["on"]),
    _fn("look", "Get a fresh camera image after moving, to check the result."),
    _fn("nod_yes", "Nod the camera like a head saying yes (quick tilt down and up). Use it to "
        "answer yes, agree, or acknowledge. Give `times` for a number of nods, or `seconds` to "
        "keep nodding for that long.",
        {"times": {"type": "integer", "description": "number of nods (default 2, max 20)"},
         "seconds": {"type": "number", "description": "keep nodding for this long (max 60)"},
         "until_stopped": {"type": "boolean", "description": "keep going until the person says stop"}}),
    _fn("shake_no", "Shake the camera like a head saying no (quick pan left and right). Use it "
        "to answer no or disagree. Give `times` for a number of shakes, or `seconds` to keep "
        "shaking for that long.",
        {"times": {"type": "integer", "description": "number of shakes (default 2, max 20)"},
         "seconds": {"type": "number", "description": "keep shaking for this long (max 60)"},
         "until_stopped": {"type": "boolean", "description": "keep going until the person says stop"}}),
    _fn("sweep", "Pan slowly back and forth between two pan angles (scanning or patrolling) at "
        "the current tilt. Use `passes` for a number of one-way passes or `total_seconds` for "
        "a duration.",
        {"from_pan": {"type": "number", "description": "degrees, default -60"},
         "to_pan": {"type": "number", "description": "degrees, default 60"},
         "seconds_per_pass": {"type": "number", "description": "speed: seconds for one pass, default 8"},
         "passes": {"type": "integer", "description": "one-way passes (2 = there and back)"},
         "total_seconds": {"type": "number", "description": "keep sweeping this long (max 1800)"},
         "until_stopped": {"type": "boolean", "description": "keep going until the person says stop"}}),
    _fn("wait", "Pause before the next action, e.g. 'look left, wait 3 seconds, look right'.",
        {"seconds": {"type": "number", "description": "max 120"}}, ["seconds"]),
    _fn("visit", "Look at several things in the CURRENT image one after another, pausing at "
        "each. Give every target's image position. Use for 'look at each X', 'one after another'.",
        {"targets": {"type": "array", "description": "in visiting order",
                     "items": {"type": "object", "properties": {
                         "x": {"type": "number", "description": "0 = left edge, 1 = right edge"},
                         "y": {"type": "number", "description": "0 = top edge, 1 = bottom edge"},
                         "label": {"type": "string", "description": "short name, e.g. 'black mug'"}},
                         "required": ["x", "y"]}},
         "seconds_each": {"type": "number", "description": "pause at each, default 2"},
         "focus": {"type": "boolean", "description": "zoom in a little while visiting"},
         "rounds": {"type": "integer", "description": "times through the list, default 1"},
         "until_stopped": {"type": "boolean", "description": "keep going until the person says stop"}}, ["targets"]),
    _fn("keep_going", "Keep working on an ongoing task: you get a fresh image every few "
        "seconds and continue until the task is complete or the person says stop.",
        {"every_seconds": {"type": "number", "description": "how often to check, default 3"}}),
    _fn("finish", "End an ongoing task started with keep_going."),
    _fn("stop", "Stop any ongoing sweep or gesture immediately."),
]

# Moves that get an automatic fresh-image check. Not visit: a tour is complete in itself, and
# a fresh look after it only invites the model to tour again.
MOTION_TOOLS = {"look_at", "turn", "aim", "center", "zoom", "reset", "focus"}

# Said on its own, these stop everything at once, without asking the model.
STOP_RE = re.compile(r"^\W*(?:ok(?:ay)?\W+|please\W+)?(?:stop|halt|freeze|enough|that'?s enough|"
                     r"cancel|stop (?:it|now|that|moving|please)|you can stop(?: now)?)\W*$", re.I)
FOCUS_DEFAULT = 1.5


class LLMError(RuntimeError):
    pass


class OllamaClient:
    """Minimal client for Ollama's /api/chat (stdlib only)."""

    def __init__(self, host: str = DEFAULT_HOST, model: str = DEFAULT_MODEL,
                 keep_alive: str = "30m", timeout: float = 300.0):
        self.host, self.model, self.keep_alive, self.timeout = host.rstrip("/"), model, keep_alive, timeout

    def _post(self, path: str, body: dict, timeout: float | None = None) -> dict:
        req = urllib.request.Request(self.host + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise LLMError(f"{self.model}: HTTP {e.code} {e.read().decode(errors='replace')[:200]}") from e
        except urllib.error.URLError as e:
            raise LLMError(f"can't reach Ollama at {self.host} ({e.reason}). "
                           "Start it with: ollama serve") from e

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        body = {"model": self.model, "messages": messages, "stream": False, "think": False,
                "keep_alive": self.keep_alive, "options": {"temperature": 0.2}}
        if tools:
            body["tools"] = tools
        return self._post("/api/chat", body)["message"]

    def transcribe(self, wav: bytes) -> str:
        """Speech to text with the model's audio input. Ollama takes audio (WAV) in the same
        `images` field as pictures; Gemma 4 accepts both."""
        from .voice import TRANSCRIBE_PROMPT
        body = {"model": self.model, "stream": False, "think": False, "keep_alive": self.keep_alive,
                "options": {"temperature": 0.0},
                "messages": [{"role": "user", "content": TRANSCRIBE_PROMPT,
                              "images": [base64.b64encode(wav).decode()]}]}
        return self._post("/api/chat", body, timeout=60)["message"].get("content", "")

    def warm_up(self) -> None:
        """Load the model into memory (the first load can take a minute or more)."""
        self._post("/api/generate", {"model": self.model, "prompt": "", "keep_alive": self.keep_alive})


@dataclass
class Turn:
    instruction: str
    reply: str = ""
    actions: list[str] = field(default_factory=list)
    seconds: float = 0.0
    error: str | None = None


class Brain:
    """Runs instructions through the model on a background thread and executes its tool calls."""

    MAX_ROUNDS = 40       # model calls per instruction (act, look, correct, next step, reply)
    HISTORY_TURNS = 4     # previous instructions kept as text-only context
    SETTLE_S = 1.2        # wait for the gimbal before taking a fresh look
    MAX_AUTO_LOOKS = 12   # automatic result checks per instruction
    KEEP_TAIL = 16        # recent messages kept in a long task (older ones are dropped)
    MAX_TASK_S = 1800.0   # cap for keep_going tasks

    def __init__(self, core: BotCore, client: OllamaClient | None = None,
                 hfov: float = HFOV_DEG, vfov: float = VFOV_DEG):
        self.core = core
        self.client = client or OllamaClient()
        self.hfov, self.vfov = hfov, vfov
        self._pool = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="linkbot-brain")
        self._history: list[dict] = []
        self._listeners: list[Callable[[str, object], None]] = []
        self._lock = threading.Lock()
        self.ready = threading.Event()
        self._interrupt = threading.Event()
        self._zoomed = False
        self._watch: float | None = None   # keep_going interval while an ongoing task runs
        self._busy = threading.Event()

    # -- events: ("thinking", instruction) ("action", text) ("note", text: an ongoing task's
    #    update) ("reply", Turn) ("error", Turn) ("ready", model)
    def on_event(self, fn: Callable[[str, object], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(fn)
        return lambda: self._listeners.remove(fn) if fn in self._listeners else None

    def _emit(self, kind: str, payload) -> None:
        with self._lock:
            fns = list(self._listeners)
        for fn in fns:
            try:
                fn(kind, payload)
            except Exception:
                log.exception("brain listener failed")

    def warm_up(self) -> cf.Future:
        def run():
            try:
                self.client.warm_up()
            except Exception as e:
                self._emit("error", Turn("(loading model)", error=str(e)))
                raise
            self.ready.set()
            self._emit("ready", self.client.model)
        return self._pool.submit(run)

    def ask(self, instruction: str) -> cf.Future:
        """Queue an instruction. Returns a Future[Turn]; events report progress.

        A new instruction interrupts the one in progress (its long actions stop), the way a
        person would expect "actually, stop that and do this" to work.
        """
        if STOP_RE.match(instruction):
            busy = self.busy
            self.interrupt()
            self.core.stop_motion()
            turn = Turn(instruction, reply="Stopped.", actions=["stopped"])
            if not busy:  # a running instruction reports its own "Stopped."
                self._emit("reply", turn)
            fut: cf.Future = cf.Future()
            fut.set_result(turn)
            return fut
        if self.busy:
            self.interrupt()
        return self._pool.submit(self._run, instruction)

    @property
    def busy(self) -> bool:
        return self._busy.is_set()

    def interrupt(self) -> None:
        """Stop the current instruction: cancels waits and running sweeps/gestures."""
        self._interrupt.set()
        self.core.stop_routine()

    def _await(self, fut: cf.Future) -> bool:
        """Wait for a routine, staying responsive to interrupt(). Returns True if it completed."""
        while True:
            try:
                return bool(fut.result(timeout=0.1))
            except cf.TimeoutError:
                if self._interrupt.is_set():
                    self.core.stop_routine()
                    return False

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    # -- internals -----------------------------------------------------------
    def _frame_b64(self) -> str | None:
        f = self.core.latest_frame
        return base64.b64encode(f[0]).decode() if f else None

    def _state_text(self) -> str:
        st = self.core.status
        return (f"Camera state: pan {st.target_pan:.0f}°, tilt {st.target_tilt:.0f}°, "
                f"zoom {st.zoom / 100:.1f}x, mode {st.mode}, framing {st.composition or 'n/a'}, "
                f"privacy {'on' if st.privacy else 'off'}.")

    def _user_message(self, text: str, instruction: bool = True) -> dict:
        msg = {"role": "user",
               "content": f"{self._state_text()}\n" + (f"Instruction: {text}" if instruction else text)}
        img = self._frame_b64()
        if img:
            msg["images"] = [img]
        else:
            msg["content"] += "\n(No camera image is available right now.)"
        return msg

    def _run(self, instruction: str) -> Turn:
        self._interrupt.clear()
        self._busy.set()
        try:
            return self._run_turn(instruction)
        finally:
            self._busy.clear()

    def _trim(self, messages: list[dict], head: int) -> list[dict]:
        """Bound a long task's context: keep the head (system, history, instruction) and the
        recent tail, starting the tail at a user message so tool results keep their call.
        Only the newest image is sent; older user messages keep their text."""
        if len(messages) > head + self.KEEP_TAIL:
            tail = messages[-self.KEEP_TAIL:]
            while tail and tail[0]["role"] != "user":
                tail = tail[1:]
            messages = messages[:head] + tail
        last_img = max((i for i, m in enumerate(messages) if m.get("images")), default=-1)
        return [m if i == last_img or "images" not in m else
                {k: v for k, v in m.items() if k != "images"} for i, m in enumerate(messages)]

    def _run_turn(self, instruction: str) -> Turn:
        turn = Turn(instruction)
        t0 = time.monotonic()
        self._emit("thinking", instruction)
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, *self._history,
                    self._user_message(instruction)]
        head = len(messages)
        auto_looks = rounds = 0
        # Moves zoom back out to 1x (BotCore.auto_unzoom) unless this instruction is the one
        # that zoomed or focused: then follow-up moves are refinements and keep the zoom.
        self._zoomed = False
        self._watch = None
        last_note = ""
        try:
            while True:
                if self._interrupt.is_set():
                    turn.reply = "Stopped."
                    break
                if self._watch is not None and time.monotonic() - t0 > self.MAX_TASK_S:
                    turn.reply = "Stopped: that ran for the maximum time."
                    break
                if rounds >= self.MAX_ROUNDS and self._watch is None:
                    turn.reply = turn.reply or "Stopped after many steps."
                    break
                rounds += 1
                messages = self._trim(messages, head)
                msg = self.client.chat(messages, TOOLS)
                calls = msg.get("tool_calls") or []
                text = (msg.get("content") or "").strip()
                messages.append({"role": "assistant", "content": msg.get("content", ""),
                                 **({"tool_calls": calls} if calls else {})})
                if not calls:
                    if self._watch is None:
                        turn.reply = text
                        break
                    # ongoing task: report anything new, then look again after the interval
                    if text and text != last_note:
                        self._emit("note", text)
                        last_note = turn.reply = text
                    if time.monotonic() - t0 > self.MAX_TASK_S:
                        turn.reply = "Stopped: that ran for the maximum time."
                        break
                    if self._interrupt.wait(self._watch):
                        turn.reply = "Stopped."
                        break
                    rounds = 0
                    messages.append(self._user_message(
                        f"(ongoing task, new image) The task is still: \u201c{instruction}\u201d. "
                        "Continue it: act if needed, call finish if it is complete, or reply with "
                        "an empty message if nothing needs doing or saying.", instruction=False))
                    continue
                fresh_look = moved = finished = False
                for call in calls:
                    if self._interrupt.is_set():
                        break
                    fn = call.get("function", {})
                    name, args = fn.get("name", ""), fn.get("arguments") or {}
                    if isinstance(args, str):
                        args = json.loads(args or "{}")
                    result = self._execute(name, args)
                    moved |= name in MOTION_TOOLS
                    finished |= name == "finish"
                    if name == "look":
                        fresh_look = True
                    elif name not in ("keep_going", "finish"):
                        shown = result.split("\n", 1)[0]  # later lines are notes for the model
                        turn.actions.append(shown)
                        self._emit("action", shown)
                    messages.append({"role": "tool", "tool_name": name, "content": result})
                if finished:
                    turn.reply = text or last_note or "Done."
                    break
                # After moving, show the model the result before it goes on or replies, so it
                # continues from what the camera shows, not what it intended.
                auto = moved and not fresh_look and auto_looks < self.MAX_AUTO_LOOKS
                if fresh_look or auto:
                    auto_looks += auto
                    if self._interrupt.wait(self.SETTLE_S):
                        continue
                    messages.append(self._user_message(
                        f"(fresh image after your actions) The instruction was: \u201c{instruction}\u201d. "
                        "Check the image. If this step is not right yet, correct it. If steps of "
                        "the instruction remain, do the next one now. Reply only when all of it "
                        "is done.", instruction=False))
        except Exception as e:  # report, don't kill the worker
            turn.error = str(e)
            turn.seconds = time.monotonic() - t0
            self._emit("error", turn)
            return turn
        finally:
            self._watch = None
        turn.seconds = time.monotonic() - t0
        if not turn.reply:
            turn.reply = "Done." if turn.actions else "I'm not sure what to do."
        self._history += [{"role": "user", "content": instruction},
                          {"role": "assistant", "content": turn.reply}]
        self._history = self._history[-2 * self.HISTORY_TURNS:]
        self._emit("reply", turn)
        return turn

    def _visit(self, a: dict, forever: bool) -> str:
        st = self.core.status
        zoom = max(1.0, st.zoom / 100)
        pts = _target_points(a.get("targets"))
        if not pts:
            return "error: visit needs targets with x and y"
        # all positions come from the same image, so convert them to absolute aims now
        stops, names = [], []
        for i, (x, y, label) in enumerate(pts):
            x, y = clamp(x, (0, 1)), clamp(y, (0, 1))
            stops.append((st.target_pan + (x - 0.5) * self.hfov / zoom,
                          st.target_tilt + (0.5 - y) * self.vfov / zoom))
            names.append(label or f"target {i + 1}")
        z = None
        if a.get("focus"):
            lo, hi = st.zoom_range if st.zoom_range[1] else (100, 400)
            z = int(clamp(round(zoom * FOCUS_DEFAULT * 100), (lo, hi)))
            self._zoomed = True
        rounds = int(clamp(float(a.get("rounds") or 1), (1, 50)))
        fut = self.core.tour(stops, clamp(float(a.get("seconds_each") or 2), (0.3, 60)),
                             rounds=rounds, duration=self.core.MAX_ROUTINE_S if forever else None,
                             zoom=z, on_stop=lambda i: self._emit("action", f"looking at {names[i]}"))
        completed = self._await(fut)
        what = f"visited {len(stops)}: " + ", ".join(names)
        what += " (until stopped)" if forever else f" x{rounds}" if rounds > 1 else ""
        if not completed:
            return what + " (interrupted)"
        return what + "\n(The tour is complete: do not repeat it; go on with any remaining steps or reply.)"

    def _execute(self, name: str, a: dict) -> str:
        """Run one tool call against the core; returns a short result string for the model."""
        c = self.core
        st = c.status
        zoom = max(1.0, st.zoom / 100)
        try:
            if name == "look_at":
                x, y = clamp(float(a["x"]), (0, 1)), clamp(float(a["y"]), (0, 1))
                dpan = (x - 0.5) * self.hfov / zoom
                dtilt = (0.5 - y) * self.vfov / zoom
                pan = clamp(st.target_pan + dpan, PAN_LIMITS)
                tilt = clamp(st.target_tilt + dtilt, TILT_LIMITS)
                c.goto(pan, tilt, keep_zoom=self._zoomed).result(10)
                return f"centred on image point ({x:.2f}, {y:.2f}): now pan {pan:.0f}°, tilt {tilt:.0f}°"
            if name == "focus":
                x, y = clamp(float(a["x"]), (0, 1)), clamp(float(a["y"]), (0, 1))
                # aim first, using the field of view at the zoom the model saw
                pan = clamp(st.target_pan + (x - 0.5) * self.hfov / zoom, PAN_LIMITS)
                tilt = clamp(st.target_tilt + (0.5 - y) * self.vfov / zoom, TILT_LIMITS)
                c.goto(pan, tilt, keep_zoom=True).result(10)
                self._zoomed = True
                k = clamp(float(a.get("amount") or FOCUS_DEFAULT), (1.1, 3.0))
                lo, hi = st.zoom_range if st.zoom_range[1] else (100, 400)
                z = int(clamp(round(zoom * k * 100), (lo, hi)))
                c.set_zoom(z).result(10)
                note = " (already at maximum zoom)" if z <= st.zoom else ""
                return (f"focused on image point ({x:.2f}, {y:.2f}): pan {pan:.0f}°, tilt {tilt:.0f}°, "
                        f"zoom {z / 100:.1f}x{note}")
            if name == "reset":
                c.reset().result(10)
                return "reset: pan 0°, tilt 0°, zoom 1.0x, tracking off"
            if name == "turn":
                c.step(float(a.get("pan", 0)), float(a.get("tilt", 0)), keep_zoom=self._zoomed).result(10)
                s = c.status
                return f"turned to pan {s.target_pan:.0f}°, tilt {s.target_tilt:.0f}°"
            if name == "aim":
                pan, tilt = clamp(float(a["pan"]), PAN_LIMITS), clamp(float(a["tilt"]), TILT_LIMITS)
                c.goto(pan, tilt, keep_zoom=self._zoomed).result(10)
                return f"aimed at pan {pan:.0f}°, tilt {tilt:.0f}°"
            if name == "center":
                c.center(keep_zoom=self._zoomed).result(10)
                return "centred (pan 0°, tilt 0°)"
            if name == "zoom":
                f = clamp(float(a["factor"]), (1.0, 4.0))
                c.set_zoom(round(f * 100)).result(10)
                self._zoomed = f > 1.0
                return f"zoom {f:.1f}x"
            if name == "set_tracking":
                on = bool(a["on"])
                c.set_tracking(on).result(10)
                return f"AI tracking {'on' if on else 'off'}"
            if name == "set_framing":
                c.set_composition(FRAMINGS[a["style"]]).result(10)
                return f"framing {a['style']}"
            if name == "set_mode":
                c.set_mode(MODES[a["mode"]]).result(10)
                return f"mode {a['mode']}"
            if name == "set_privacy":
                on = bool(a["on"])
                c.set_privacy(on).result(10)
                return f"privacy {'on' if on else 'off'}"
            if name == "look":
                return "fresh image follows"
            forever = bool(a.get("until_stopped"))
            if name in ("nod_yes", "shake_no"):
                times = int(clamp(float(a.get("times") or 2), (1, 20)))
                secs = a.get("seconds")
                secs = clamp(float(secs), (0.5, 60)) if secs else None
                if forever:
                    secs = c.MAX_ROUTINE_S
                fn = c.nod if name == "nod_yes" else c.shake
                completed = self._await(fn(cycles=times, duration=secs))
                verb = "nodded yes" if name == "nod_yes" else "shook head no"
                what = (f"{verb} until stopped" if forever else f"{verb} for {secs:.0f} s" if secs
                        else f"{verb} {times} times")
                return what if completed else f"{what} (interrupted)"
            if name == "sweep":
                passes = a.get("passes")
                total = c.MAX_ROUTINE_S if forever else a.get("total_seconds")
                fut = c.sweep(float(a.get("from_pan", -60)), float(a.get("to_pan", 60)),
                              clamp(float(a.get("seconds_per_pass") or 8), (2, 120)),
                              duration=clamp(float(total), (1, c.MAX_ROUTINE_S)) if total else None,
                              passes=int(clamp(float(passes), (1, 100))) if passes else None)
                completed = self._await(fut)
                return ("swept" + (" until stopped" if forever else f" for {float(total):.0f} s"
                                   if total else f" {passes or 2} passes")
                        + ("" if completed else " (interrupted)"))
            if name == "wait":
                secs = clamp(float(a["seconds"]), (0, 120))
                interrupted = self._interrupt.wait(secs)
                return f"waited {secs:.0f} s" + (" (interrupted)" if interrupted else "")
            if name == "visit":
                return self._visit(a, forever)
            if name == "keep_going":
                self._watch = clamp(float(a.get("every_seconds") or 3), (1, 60))
                return (f"ongoing: you will get a new image every {self._watch:.0f} s. "
                        "Reply now (or with an empty message).")
            if name == "finish":
                self._watch = None
                return "task finished"
            if name == "stop":
                c.stop_routine()
                c.stop_motion().result(10)
                return "stopped"
            return f"error: unknown tool {name}"
        except (KeyError, ValueError, TypeError) as e:
            return f"error: bad arguments for {name}: {e}"
        except Exception as e:
            return f"error: {name} failed: {e}"


def _target_points(raw) -> list[tuple[float, float, str]]:
    """Accept [{x, y, label}] or [[x, y], ...] (models vary); drop malformed entries."""
    if isinstance(raw, str):
        raw = json.loads(raw)
    out = []
    for t in raw or []:
        try:
            if isinstance(t, dict):
                out.append((float(t["x"]), float(t["y"]), str(t.get("label") or "")))
            else:
                out.append((float(t[0]), float(t[1]), str(t[2]) if len(t) > 2 else ""))
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return out
