"""BotCore: the single owner of the camera, shared by every frontend and future bot module.

    frontends (TUI, Qt) ─┐                       ┌─> status listeners (~2 Hz)
    gesture / voice  ────┼─> command API ─> worker thread ─> Link SDK
                         │                       └─> event listeners (errors, info)
    FrameSource (ffmpeg MJPEG) ──────────────────────> frame listeners (JPEG bytes)

* All SDK calls run on one worker thread: the SDK documents no thread safety.
* FrameSource keeps a video stream open, which is also what keeps the Link 2 gimbal awake.
* Frames are passed as JPEG bytes (no decoding in the core); consumers decode as needed.
* Listener callbacks run on core threads, so frontends must marshal to their UI thread.
"""
from __future__ import annotations

import concurrent.futures as cf
import dataclasses
import logging
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .camera import PRODUCT_IDS, Composition, LinkCamera, LinkError, VideoMode, list_cameras

log = logging.getLogger("linkbot.core")

PAN_LIMITS = (-145.0, 145.0)  # degrees, from the SDK header
TILT_LIMITS = (-45.0, 90.0)


def clamp(v: float, lo_hi: tuple[float, float]) -> float:
    return max(lo_hi[0], min(lo_hi[1], v))


@dataclass
class Status:
    connected: bool = False
    model: str = ""
    serial: str = ""
    firmware: str = ""
    streaming: bool = False  # camera reports an open video stream (gimbal awake)
    cpu_temp: int = 0
    sensor_temp: int = 0
    pan: float = 0.0
    tilt: float = 0.0
    target_pan: float = 0.0
    target_tilt: float = 0.0
    zoom: int = 100
    zoom_range: tuple[int, int] = (100, 400)
    mode: str = "normal"
    composition: str = ""
    privacy: bool = False
    fps: float = 0.0
    video: str = "stopped"  # stopped | starting | running | error: ...
    video_size: tuple[int, int] = (0, 0)
    video_fps: int = 0
    formats: tuple[tuple[int, int, int], ...] = ()  # supported (width, height, fps)
    updated: float = field(default_factory=time.time)


@dataclass
class VideoConfig:
    device: str | None = None  # default: /dev/video<N> of the opened camera
    width: int = 1280
    height: int = 720
    fps: int = 30
    enabled: bool = True


# ---------------------------------------------------------------------------
class JpegSplitter:
    """Split a concatenated MJPEG byte stream into individual JPEG frames."""

    SOI, EOI = b"\xff\xd8", b"\xff\xd9"

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        self._buf += data
        frames = []
        while True:
            start = self._buf.find(self.SOI)
            if start < 0:
                # keep a trailing 0xFF: it may be the first half of a split SOI marker
                keep = self._buf[-1:] == b"\xff"
                del self._buf[:len(self._buf) - (1 if keep else 0)]
                break
            end = self._buf.find(self.EOI, start + 2)
            if end < 0:
                if start:
                    del self._buf[:start]
                break
            frames.append(bytes(self._buf[start:end + 2]))
            del self._buf[:end + 2]
        return frames


class FrameSource:
    """Reads MJPEG from a V4L2 device through ffmpeg (stream copy, no decoding)."""

    def __init__(self, cfg: VideoConfig, on_frame: Callable[[bytes, float], None],
                 on_state: Callable[[str], None]):
        self.cfg = cfg
        self._on_frame = on_frame
        self._on_state = on_state
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.fps = 0.0

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="linkbot-video", daemon=True)
        self._thread.start()

    @staticmethod
    def _kill(p: subprocess.Popen | None) -> None:
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=3)

    def stop(self) -> None:
        """Stop capture and release the device. Blocks until ffmpeg has exited."""
        self._stop.set()
        self._kill(self._proc)  # unblocks the reader thread
        if self._thread:
            self._thread.join(timeout=8)
        self._kill(self._proc)  # in case the thread spawned one while we were stopping

    def _cmd(self) -> list[str]:
        c = self.cfg
        return [shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "v4l2", "-input_format", "mjpeg", "-video_size", f"{c.width}x{c.height}",
                "-framerate", str(c.fps), "-i", c.device, "-c:v", "copy", "-f", "mjpeg", "pipe:1"]

    def _run(self) -> None:
        while not self._stop.is_set():
            self._on_state("starting")
            try:
                self._proc = subprocess.Popen(self._cmd(), stdin=subprocess.DEVNULL,
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as e:
                self._on_state(f"error: {e}")
                return
            splitter, n, t_win = JpegSplitter(), 0, time.monotonic()
            running = False
            try:
                while not self._stop.is_set():
                    chunk = self._proc.stdout.read1(65536)
                    if not chunk:
                        break
                    for jpg in splitter.feed(chunk):
                        if not running:
                            running = True
                            self._on_state("running")
                        n += 1
                        now = time.monotonic()
                        if now - t_win >= 1.0:
                            self.fps, n, t_win = n / (now - t_win), 0, now
                        self._on_frame(jpg, time.time())
            finally:
                # Always reap our own ffmpeg: a leaked process keeps /dev/videoN busy.
                if self._stop.is_set():
                    self._kill(self._proc)
            self.fps = 0.0
            if self._stop.is_set():
                break
            self._proc.wait()
            err = (self._proc.stderr.read() or b"").decode(errors="replace").strip().splitlines()
            self._on_state(f"error: {err[-1] if err else 'ffmpeg exited'}; retrying")
            self._stop.wait(3.0)
        self._on_state("stopped")


# ---------------------------------------------------------------------------
Listener = Callable[..., None]


class BotCore:
    """Thread-safe facade over one Link camera. Use start()/stop() or as a context manager."""

    def __init__(self, index: int = 0, video: VideoConfig | None = None, lib=None,
                 camera_factory=LinkCamera, frame_source_factory=FrameSource,
                 poll_interval: float = 0.5):
        self.index = index
        self.video_cfg = video or VideoConfig()
        self._lib = lib
        self._camera_factory = camera_factory
        self._frame_source_factory = frame_source_factory
        self._poll_interval = poll_interval
        self._cam: LinkCamera | None = None
        self._frames: FrameSource | None = None
        self._q: queue.Queue = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._running = threading.Event()
        self._lock = threading.Lock()
        self._status_emit_lock = threading.RLock()
        self._video_lock = threading.Lock()
        self._video_gen = 0
        self._routine_lock = threading.Lock()
        self._routine_cur: tuple[threading.Event, threading.Thread] | None = None
        self._zoom_cmd: int | None = None  # last commanded zoom, ahead of the status readback
        self._listeners: dict[str, list[Listener]] = {"status": [], "frame": [], "event": []}
        self._status = Status()
        self._target = (0.0, 0.0)
        self.latest_frame: tuple[bytes, float] | None = None

    # -- listeners -------------------------------------------------------
    def _subscribe(self, kind: str, fn: Listener) -> Callable[[], None]:
        with self._lock:
            self._listeners[kind].append(fn)

        def unsubscribe():
            with self._lock:
                if fn in self._listeners[kind]:
                    self._listeners[kind].remove(fn)
        return unsubscribe

    def on_status(self, fn: Callable[[Status], None]):
        return self._subscribe("status", fn)

    def on_frame(self, fn: Callable[[bytes, float], None]):
        """fn(jpeg_bytes, unix_time) for every frame, called on the video thread."""
        return self._subscribe("frame", fn)

    def on_event(self, fn: Callable[[str, str], None]):
        """fn(level, message) for errors and notable actions."""
        return self._subscribe("event", fn)

    def _emit(self, kind: str, *args) -> None:
        with self._lock:
            fns = list(self._listeners[kind])
        for fn in fns:
            try:
                fn(*args)
            except Exception:  # a broken listener must not kill core threads
                log.exception("%s listener failed", kind)

    def _event(self, level: str, msg: str) -> None:
        getattr(log, level if level in ("info", "warning", "error") else "info")(msg)
        self._emit("event", level, msg)

    @property
    def status(self) -> Status:
        with self._lock:
            return dataclasses.replace(self._status)

    def _update(self, **kw) -> None:
        # Snapshot + emit under one (reentrant) lock so listeners never see an older
        # status after a newer one when several core threads update concurrently.
        with self._status_emit_lock:
            with self._lock:
                self._status = dataclasses.replace(self._status, updated=time.time(), **kw)
                st = dataclasses.replace(self._status)
            self._emit("status", st)

    # -- lifecycle -------------------------------------------------------
    def start(self) -> "BotCore":
        if self._running.is_set():
            return self
        self._running.set()
        worker = threading.Thread(target=self._work, name="linkbot-cmd", daemon=True)
        worker.start()
        self._threads = [worker]
        self.submit(self._open).result()
        if self.video_cfg.enabled:
            self._frames = self._new_frame_source()
            self._frames.start()
        poller = threading.Thread(target=self._poll, name="linkbot-poll", daemon=True)
        poller.start()
        self._threads.append(poller)
        return self

    def stop(self) -> None:
        if not self._running.is_set():
            return
        self.stop_routine()
        with self._video_lock:
            if self._frames:
                self._frames.stop()
        self._running.clear()
        self._q.put(None)
        for t in self._threads:
            t.join(timeout=5)
        if self._cam:
            self._cam.close()
            self._cam = None
        self._update(connected=False, streaming=False, fps=0.0)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    # -- threads ---------------------------------------------------------
    def submit(self, fn: Callable[[LinkCamera], object] | Callable[[], object]) -> cf.Future:
        """Run fn on the command thread. Returns a Future."""
        fut: cf.Future = cf.Future()
        if not self._running.is_set():
            fut.set_exception(RuntimeError("core not started"))
            return fut
        self._q.put((fn, fut))
        return fut

    def _work(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            fn, fut = item
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(fn())
            except Exception as e:
                fut.set_exception(e)
                self._event("error", str(e))

    def _poll(self) -> None:
        pending: cf.Future | None = None
        while self._running.is_set():
            if pending is None or pending.done():
                pending = self.submit(self._read_status)
            time.sleep(self._poll_interval)

    def _new_frame_source(self):
        """Create a FrameSource whose callbacks are ignored once a newer source replaces it,
        so a late "stopped" from the old stream can't overwrite the new stream's state."""
        self._video_gen += 1
        gen = self._video_gen

        def on_frame(jpg, ts):
            if gen == self._video_gen:
                self._frame(jpg, ts)

        def on_state(state):
            if gen == self._video_gen:
                self._video_state(state)
        return self._frame_source_factory(self.video_cfg, on_frame, on_state)

    def _frame(self, jpg: bytes, ts: float) -> None:
        self.latest_frame = (jpg, ts)
        self._emit("frame", jpg, ts)

    def _video_state(self, state: str) -> None:
        if state.startswith("error"):
            self._event("warning", f"video: {state}")
        self._update(video=state)

    # -- command-thread helpers (only call via submit) --------------------
    def _open(self) -> None:
        if self._lib is not None:
            self._cam = self._camera_factory(self.index, lib=self._lib)
        else:
            self._cam = self._camera_factory(self.index)
        cam = self._cam
        info = cam.info()
        model = info.get("camera_type", "")
        if self._lib is None:
            for c in list_cameras():
                if c.index == self.index:
                    model = PRODUCT_IDS.get(c.product_id, model)
                    if self.video_cfg.device is None:
                        self.video_cfg.device = f"/dev/video{c.video_index}"
        if self.video_cfg.device is None:
            self.video_cfg.device = f"/dev/video{self.index}"
        try:
            zr = cam.zoom_range()
        except LinkError:
            zr = (100, 400)
        try:
            formats = tuple(cam.media_formats())
        except (LinkError, AttributeError):
            formats = ()
        c = self.video_cfg
        self._update(connected=True, model=model, serial=info.get("serial", ""),
                     firmware=info.get("host_firmware", ""), zoom_range=zr, formats=formats,
                     video_size=(c.width, c.height), video_fps=c.fps)
        self._event("info", f"connected to {model} ({info.get('serial', '?')})")

    def _read_status(self) -> None:
        cam = self._cam
        if cam is None:
            return
        kw: dict = {}
        try:
            kw.update(cam.device_status())
        except LinkError:
            pass
        for key, fn in (("zoom", cam.get_zoom), ("privacy", cam.get_privacy)):
            try:
                kw[key] = fn()
            except LinkError:
                pass
        try:
            kw["pan"], kw["tilt"] = cam.get_position()
        except LinkError:
            pass
        try:
            m = cam.get_mode()
            kw["mode"] = m.name.lower() if isinstance(m, VideoMode) else str(m)
        except LinkError:
            pass
        try:
            kw["composition"] = cam.get_composition().name.lower()
        except (LinkError, ValueError):
            pass
        kw["fps"] = self._frames.fps if self._frames else 0.0
        self._update(**kw)

    # -- public command API (thread-safe, non-blocking; returns Futures) ---
    # Zoom belongs to what it was zoomed on ("focus"): when the camera turns away, it zooms
    # back out to 1x. Moves that are part of focusing pass keep_zoom=True. Set
    # auto_unzoom = False to keep the zoom through every move.
    auto_unzoom = True

    def _unzoom(self) -> None:
        st = self.status
        lo = st.zoom_range[0] or 100
        with self._lock:
            z = max(self._zoom_cmd or 0, st.zoom)
        if self.auto_unzoom and z > lo:
            self.set_zoom(lo)

    def move(self, pan: int, tilt: int, speed: int = 5, keep_zoom: bool = False) -> cf.Future:
        """Continuous motion: pan/tilt in {-1,0,1}. Call stop() to halt."""
        if (pan or tilt) and not keep_zoom:
            self._unzoom()
        return self.submit(lambda: self._cam.move(pan, tilt, speed))

    def stop_motion(self) -> cf.Future:
        return self.submit(lambda: self._cam.stop())

    def goto(self, pan: float, tilt: float, keep_zoom: bool = False) -> cf.Future:
        """Absolute aim. Zooms back out to 1x unless keep_zoom (see auto_unzoom)."""
        if not keep_zoom:
            self._unzoom()
        with self._lock:
            fut = self._goto_locked(pan, tilt)
        self._publish_target()
        return fut

    def _publish_target(self) -> None:
        # Publish the new target right away so UIs don't snap back to the old one while
        # the command is still queued.
        with self._lock:
            pan, tilt = self._target
        self._update(target_pan=pan, target_tilt=tilt)

    def _goto_locked(self, pan: float, tilt: float) -> cf.Future:
        # Target is recorded synchronously so back-to-back step() calls compose correctly.
        pan, tilt = clamp(pan, PAN_LIMITS), clamp(tilt, TILT_LIMITS)
        self._target = (pan, tilt)

        def do():
            self._cam.set_position(pan, tilt)
            self._update(target_pan=pan, target_tilt=tilt)
        return self.submit(do)

    def step(self, dpan: float = 0.0, dtilt: float = 0.0, keep_zoom: bool = False) -> cf.Future:
        """Move relative to the last commanded target (readback is invalid while parked)."""
        if not keep_zoom and (dpan or dtilt):
            self._unzoom()
        with self._lock:
            pan, tilt = self._target
            fut = self._goto_locked(pan + dpan, tilt + dtilt)
        self._publish_target()
        return fut

    def center(self, keep_zoom: bool = False) -> cf.Future:
        return self.goto(0, 0, keep_zoom=keep_zoom)

    def reset(self) -> cf.Future:
        """Back to the home pose: stop any routine, tracking off, gimbal straight ahead, zoom 1x.

        Tracking is turned off because it would immediately move the gimbal again.
        The returned Future completes once the zoom is back at 1x (commands run in order).
        """
        self.stop_routine()
        if self.status.mode == "tracking":
            self.set_mode(VideoMode.NORMAL)
        self.goto(0, 0)
        self._event("info", "reset: centred, zoom 1x")
        return self.set_zoom(self.status.zoom_range[0] or 100)

    # -- routines: timed motion (gestures, sweeps) ------------------------------
    # A routine runs on its own thread as a sequence of absolute moves. Only one runs at a
    # time: starting a new one cancels the current one (latest wins), and stop_routine()
    # cancels it. Cancellation is checked between steps and during waits, so it is prompt.
    MAX_ROUTINE_S = 1800.0  # also the length of "until I say stop"

    def nod(self, amplitude: float = 12.0, cycles: int = 2, swing_s: float = 0.22,
            duration: float | None = None) -> cf.Future:
        """'Yes': tilt down and up quickly around the current aim, then return to it.

        cycles = number of nods; duration (seconds) repeats nods until it elapses instead.
        """
        return self._oscillate("tilt", amplitude, cycles, swing_s, duration, "nod (yes)")

    def shake(self, amplitude: float = 15.0, cycles: int = 2, swing_s: float = 0.22,
              duration: float | None = None) -> cf.Future:
        """'No': pan left and right quickly around the current aim, then return to it."""
        return self._oscillate("pan", amplitude, cycles, swing_s, duration, "shake (no)")

    def sweep(self, start: float = -60.0, end: float = 60.0, pass_s: float = 8.0,
              duration: float | None = None, passes: int | None = None,
              step_deg: float = 1.0) -> cf.Future:
        """Pan slowly back and forth between start and end (degrees) at the current tilt.

        Stops after `passes` one-way passes or `duration` seconds (default: one round trip).
        Stays where it ends; it does not return to the starting aim.
        """
        if passes is None and duration is None:
            passes = 2
        self.stop_routine()
        self._unzoom()  # scanning is a wide-view activity
        with self._lock:
            _, tilt = self._target
        a0, b0 = clamp(start, PAN_LIMITS), clamp(end, PAN_LIMITS)
        n = max(1, round(abs(b0 - a0) / step_deg))
        dt = max(0.02, pass_s / n)

        def steps(cancel, t_end):
            yield (a0, tilt), 1.5  # get to the start first
            a, b, done = a0, b0, 0
            while passes is None or done < passes:
                for k in range(1, n + 1):
                    yield (a + (b - a) * k / n, tilt), dt
                done += 1
                a, b = b, a

        label = f"sweep {a0:.0f}° to {b0:.0f}°"
        return self._routine(label, steps, duration, return_home=False)

    def tour(self, stops: list[tuple[float, float]], dwell_s: float = 2.0, rounds: int | None = 1,
             duration: float | None = None, zoom: int | None = None,
             on_stop: Callable[[int], None] | None = None) -> cf.Future:
        """Look at several absolute aims one after another, pausing dwell_s at each.

        rounds = times through the list; duration (seconds) keeps touring instead. zoom (100 =
        1x) is applied first and kept for the tour. on_stop(i) is called on arrival at stop i.
        """
        if not stops:
            fut: cf.Future = cf.Future()
            fut.set_result(True)
            return fut
        self.stop_routine()
        if zoom is not None:
            self.set_zoom(zoom)
        else:
            self._unzoom()
        stops = [(clamp(p, PAN_LIMITS), clamp(t, TILT_LIMITS)) for p, t in stops]
        travel = 1.0  # time to get there before the dwell starts

        def steps(cancel, t_end):
            r = 0
            while duration is not None or r < (rounds or 1):
                for i, aim in enumerate(stops):
                    yield aim, travel
                    if on_stop is not None:
                        try:
                            on_stop(i)
                        except Exception:
                            log.exception("tour on_stop failed")
                    yield aim, dwell_s
                r += 1

        label = f"tour of {len(stops)} stops" + (f" for {duration:.0f}s" if duration is not None
                                                 else f" x{rounds}" if rounds and rounds > 1 else "")
        return self._routine(label, steps, duration, return_home=False)

    def stop_routine(self) -> None:
        """Cancel the running routine (gesture or sweep), if any."""
        with self._routine_lock:
            cur = self._routine_cur
        if cur is not None:
            cur[0].set()
            cur[1].join(timeout=3)

    def _oscillate(self, axis: str, amplitude: float, cycles: int, swing_s: float,
                   duration: float | None, name: str) -> cf.Future:
        self.stop_routine()  # let a running gesture return home before taking our base aim
        with self._lock:
            base_pan, base_tilt = self._target
        cycles = max(1, int(cycles))

        def steps(cancel, t_end):
            i = 0
            # a nod starts downward, a shake starts to the left: both read naturally
            while (duration is not None) or i < cycles:
                for sign in (-1.0, 1.0):
                    off = sign * amplitude
                    if axis == "tilt":
                        yield (base_pan, clamp(base_tilt + off, TILT_LIMITS)), swing_s
                    else:
                        yield (clamp(base_pan + off, PAN_LIMITS), base_tilt), swing_s
                i += 1

        label = name if duration is None and cycles == 2 else \
            f"{name} for {duration:.0f}s" if duration is not None else f"{name} x{cycles}"
        return self._routine(label, steps, duration, return_home=True,
                             home=(base_pan, base_tilt))

    def _routine(self, name: str, steps, duration: float | None, return_home: bool,
                 home: tuple[float, float] | None = None) -> cf.Future:
        fut: cf.Future = cf.Future()
        self.stop_routine()  # latest wins
        cancel = threading.Event()
        limit = min(duration if duration is not None else self.MAX_ROUTINE_S, self.MAX_ROUTINE_S)

        def run():
            error = None
            t_end = time.monotonic() + limit
            try:
                for (pan, tilt), hold in steps(cancel, t_end):
                    if cancel.is_set() or time.monotonic() >= t_end or not self._running.is_set():
                        break
                    t0 = time.monotonic()
                    self.goto(pan, tilt, keep_zoom=True).result(5)
                    if cancel.wait(max(0.0, hold - (time.monotonic() - t0))):
                        break
                if return_home and home is not None and self._running.is_set():
                    self.goto(*home, keep_zoom=True).result(5)
            except Exception as e:
                error = e
            finally:
                with self._routine_lock:
                    if self._routine_cur is not None and self._routine_cur[0] is cancel:
                        self._routine_cur = None
            if error is not None:
                if self._running.is_set():
                    self._event("error", f"{name} failed: {error}")
                fut.set_exception(error)
            else:
                self._event("info", f"{name} (stopped)" if cancel.is_set() else name)
                fut.set_result(not cancel.is_set())

        th = threading.Thread(target=run, name="linkbot-routine", daemon=True)
        with self._routine_lock:
            self._routine_cur = (cancel, th)
        th.start()
        return fut

    def set_zoom(self, value: int) -> cf.Future:
        lo, hi = self.status.zoom_range
        with self._lock:
            self._zoom_cmd = int(clamp(value, (lo, hi))) if hi else int(value)

        def do():
            self._cam.set_zoom(value)
            self._update(zoom=self._cam.get_zoom())
        return self.submit(do)

    def zoom_by(self, delta: int) -> cf.Future:
        return self.set_zoom(self.status.zoom + delta)

    def set_mode(self, mode: VideoMode) -> cf.Future:
        def do():
            self._cam.set_mode(mode)
            self._event("info", f"mode -> {VideoMode(mode).name.lower()}")
        return self.submit(do)

    def set_tracking(self, on: bool) -> cf.Future:
        return self.set_mode(VideoMode.TRACKING if on else VideoMode.NORMAL)

    def set_composition(self, style: Composition) -> cf.Future:
        return self.submit(lambda: self._cam.set_composition(style))

    def set_privacy(self, on: bool) -> cf.Future:
        return self.submit(lambda: self._cam.set_privacy(on))

    def goto_preset(self, preset_id: int) -> cf.Future:
        return self.submit(lambda: self._cam.goto_preset(preset_id))

    def set_video(self, width: int, height: int, fps: int) -> cf.Future:
        """Change capture resolution / frame rate. Restarts only the video stream.

        Runs on a background thread (stopping ffmpeg can take a moment); returns a Future.
        Raises ValueError (via the Future) for a format the camera doesn't list.
        """
        fut: cf.Future = cf.Future()
        fmts = self.status.formats
        if fmts and (width, height, fps) not in fmts:
            fut.set_exception(ValueError(f"unsupported format {width}x{height}@{fps}"))
            return fut

        def restart():
            with self._video_lock:
                try:
                    if self._frames:
                        self._frames.stop()
                    self.video_cfg.width, self.video_cfg.height, self.video_cfg.fps = width, height, fps
                    self.video_cfg.enabled = True
                    self._update(video_size=(width, height), video_fps=fps, fps=0.0)
                    if self._running.is_set():
                        self._frames = self._new_frame_source()
                        self._frames.start()
                    self._event("info", f"video -> {width}x{height} @ {fps} fps")
                    fut.set_result(None)
                except Exception as e:  # pragma: no cover - defensive
                    self._event("error", f"video change failed: {e}")
                    fut.set_exception(e)

        threading.Thread(target=restart, name="linkbot-video-restart", daemon=True).start()
        return fut

    def run(self, fn: Callable[[LinkCamera], object]) -> cf.Future:
        """Escape hatch: run fn(camera) on the command thread for anything not wrapped here."""
        return self.submit(lambda: fn(self._cam))
