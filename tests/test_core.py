"""BotCore, JpegSplitter and TUI controller against fakes (no hardware)."""
import threading
import time

import pytest

from linkbot.camera import Composition, VideoMode
from linkbot.core import BotCore, JpegSplitter, VideoConfig
from linkbot.tui import Controller


class FakeCam:
    def __init__(self, index=0, lib=None):
        self.calls = []
        self.pos = (0.0, 0.0)
        self.zoom = 100
        self.mode = VideoMode.NORMAL
        self.thread_ids = set()

    def _rec(self, *c):
        self.thread_ids.add(threading.get_ident())
        self.calls.append(c)

    def info(self):
        return {"serial": "SN1", "camera_type": "Insta Puc2_flow", "host_firmware": "v1"}
    def zoom_range(self): return (100, 400)
    def media_formats(self):
        return [(3840, 2160, 30), (1920, 1080, 60), (1920, 1080, 30), (1280, 720, 30)]
    def device_status(self): return {"streaming": True, "cpu_temp": 40, "sensor_temp": 35}
    def get_zoom(self): return self.zoom
    def get_privacy(self): return False
    def get_position(self): return self.pos
    def get_mode(self): return self.mode
    def get_composition(self): return Composition.HALF
    def set_position(self, p, t): self._rec("goto", p, t); self.pos = (p, t)
    def set_zoom(self, z): self._rec("zoom", z); self.zoom = z
    def set_mode(self, m): self._rec("mode", m); self.mode = m
    def move(self, p, t, s): self._rec("move", p, t, s)
    def stop(self): self._rec("stop",)
    def set_composition(self, c): self._rec("comp", c)
    def set_privacy(self, on): self._rec("privacy", on)
    def goto_preset(self, i): self._rec("preset", i)
    def close(self): self._rec("close",)


class FakeFrames:
    instances = []

    def __init__(self, cfg, on_frame, on_state):
        self.cfg, self.on_frame, self.on_state, self.fps = cfg, on_frame, on_state, 30.0
        self.size = (cfg.width, cfg.height, cfg.fps)
        FakeFrames.instances.append(self)
    def start(self): self.on_state("running")
    def stop(self): self.on_state("stopped")


@pytest.fixture
def core():
    cams = []
    def factory(i, lib=None):
        cams.append(FakeCam(i))
        return cams[-1]
    c = BotCore(0, video=VideoConfig(), lib=object(), camera_factory=factory,
                frame_source_factory=FakeFrames, poll_interval=0.02)
    c.cams = cams
    with c:
        yield c


def test_splitter_handles_chunk_boundaries():
    a = b"\xff\xd8AAA\xff\xd9"
    b = b"\xff\xd8BB\xff\xd9"
    s = JpegSplitter()
    data = b"junk" + a + b
    out = []
    for i in range(0, len(data), 3):
        out += s.feed(data[i:i + 3])
    assert out == [a, b]


def test_start_connects_and_polls(core):
    deadline = time.time() + 2
    while time.time() < deadline and core.status.cpu_temp == 0:
        time.sleep(0.01)
    st = core.status
    assert st.connected and st.serial == "SN1" and st.streaming and st.cpu_temp == 40
    assert st.composition == "half" and st.video == "running"
    assert core.video_cfg.device == "/dev/video0"


def test_commands_run_on_single_worker_thread(core):
    core.goto(10, 5).result(1)
    core.step(dpan=5).result(1)
    core.set_zoom(250).result(1)
    core.set_tracking(True).result(1)
    cam = core.cams[0]
    assert ("goto", 10, 5) in cam.calls and ("goto", 15, 5) in cam.calls
    assert ("zoom", 250) in cam.calls and ("mode", VideoMode.TRACKING) in cam.calls
    assert len(cam.thread_ids) == 1 and threading.get_ident() not in cam.thread_ids


def test_goto_clamps_to_limits(core):
    core.goto(500, -500).result(1)
    assert core.cams[0].calls[-1] == ("goto", 145.0, -45.0)


def test_errors_become_events(core):
    events = []
    core.on_event(lambda lvl, msg: events.append((lvl, msg)))
    fut = core.run(lambda cam: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        fut.result(1)
    assert events and events[-1][0] == "error"


def test_frames_fan_out_and_listener_errors_are_contained(core):
    got = []
    core.on_frame(lambda jpg, ts: 1 / 0)
    unsub = core.on_frame(lambda jpg, ts: got.append(jpg))
    core._frame(b"x", 0.0)
    unsub()
    core._frame(b"y", 0.0)
    assert got == [b"x"] and core.latest_frame[0] == b"y"


def test_stop_closes_camera(core):
    core.stop()
    assert core.cams[0].calls[-1] == ("close",)
    assert core.submit(lambda: None).exception(1) is not None


def test_tui_controller_keys(core):
    ctl = Controller(core)
    assert ctl.handle("right") and ctl.handle("]") and ctl.handle("up")
    ctl.handle("+")
    ctl.handle("t")
    core.submit(lambda: None).result(1)
    calls = core.cams[0].calls
    assert ("goto", 5.0, 0.0) in calls and ("goto", 5.0, 15.0) in calls
    assert ("zoom", 120) in calls and ("mode", VideoMode.TRACKING) in calls
    assert ctl.handle("q") is False


def test_set_video_restarts_stream_with_new_format(core):
    assert core.status.formats[0] == (3840, 2160, 30)
    n = len(FakeFrames.instances)
    core.set_video(1920, 1080, 60).result(2)
    assert len(FakeFrames.instances) == n + 1
    assert FakeFrames.instances[-1].size == (1920, 1080, 60)
    st = core.status
    assert st.video_size == (1920, 1080) and st.video_fps == 60 and st.video == "running"


def test_set_video_rejects_unsupported(core):
    with pytest.raises(ValueError):
        core.set_video(640, 480, 30).result(2)


def test_tui_r_cycles_resolution(core):
    ctl = Controller(core)
    ctl.handle("r")  # current 1280x720 -> wraps to first size (4K), keeps 30 fps
    deadline = time.time() + 2
    while time.time() < deadline and core.status.video_size != (3840, 2160):
        time.sleep(0.01)
    assert core.status.video_size == (3840, 2160) and core.status.video_fps == 30


def test_stale_frame_source_state_is_ignored(core):
    old = FakeFrames.instances[-1]
    core.set_video(1920, 1080, 30).result(2)
    old.on_state("stopped")          # late report from the replaced stream
    old.on_frame(b"stale", 0.0)
    assert core.status.video == "running"
    assert core.latest_frame is None or core.latest_frame[0] != b"stale"


def test_nod_and_shake_oscillate_and_return(core):
    core.goto(10, 5).result(1)
    core.nod(amplitude=10, cycles=2, swing_s=0).result(2)
    gotos = [c[1:] for c in core.cams[0].calls if c[0] == "goto"]
    assert gotos[-5:] == [(10, -5), (10, 15), (10, -5), (10, 15), (10, 5)]  # down first, back home
    core.shake(amplitude=20, cycles=1, swing_s=0).result(2)
    gotos = [c[1:] for c in core.cams[0].calls if c[0] == "goto"]
    assert gotos[-3:] == [(-10, 5), (30, 5), (10, 5)]  # left first
    assert core.status.target_pan == 10 and core.status.target_tilt == 5


def test_gesture_clamps_at_limits(core):
    core.goto(0, 85).result(1)
    core.nod(amplitude=12, cycles=1, swing_s=0).result(2)
    tilts = [c[2] for c in core.cams[0].calls if c[0] == "goto"][-3:]
    assert tilts == [73.0, 90.0, 85.0]


def test_new_routine_replaces_running_one(core):
    first = core.nod(cycles=50, swing_s=0.05)
    second = core.shake(cycles=1, swing_s=0)
    assert first.result(3) is False          # cancelled, reported as not completed
    assert second.result(3) is True
    assert core.status.target_pan == 0 and core.status.target_tilt == 0  # nod returned home


def test_stop_routine_is_prompt(core):
    import time
    fut = core.sweep(-20, 20, pass_s=5, duration=60)
    time.sleep(0.3)
    t = time.monotonic()
    core.stop_routine()
    assert fut.result(2) is False and time.monotonic() - t < 1


def test_nod_duration_repeats_until_elapsed(core):
    import time
    t = time.monotonic()
    assert core.nod(swing_s=0.05, duration=0.6).result(3) is True
    assert 0.55 < time.monotonic() - t < 1.5
    downs = [c for c in core.cams[0].calls if c == ("goto", 0.0, -12.0)]
    assert len(downs) >= 4

def test_reset_stops_routine_tracking_and_zoom(core):
    from linkbot.camera import VideoMode
    core.set_mode(VideoMode.TRACKING).result(2)
    core._update(mode="tracking")
    core.set_zoom(300).result(2)
    sweep = core.sweep(-20, 20, pass_s=5, duration=60)
    core.reset().result(3)
    assert sweep.result(2) is False
    calls = core.cams[0].calls
    tail = calls[calls.index(("mode", VideoMode.NORMAL)):]
    assert ("goto", 0.0, 0.0) in tail and tail[-1] == ("zoom", 100)


def test_moving_zooms_back_out_unless_kept(core):
    zooms = lambda: [c for c in core.cams[0].calls if c[0] == "zoom"]  # noqa: E731
    core.set_zoom(250).result(2)
    core.goto(10, 0, keep_zoom=True).result(2)
    core.nod(cycles=1, swing_s=0).result(3)          # gestures happen in place
    assert zooms() == [("zoom", 250)]
    core.step(dpan=5).result(2)                       # turning away: back to 1x first
    assert zooms()[-1] == ("zoom", 100)
    calls = core.cams[0].calls
    assert calls.index(("zoom", 100)) < calls.index(("goto", 15.0, 0.0))
    n = len(zooms())
    core.step(dpan=5).result(2)                       # already wide: no extra zoom command
    core.move(1, 0).result(2)
    assert len(zooms()) == n
    core.set_zoom(200).result(2)
    core.move(0, 1).result(2)                         # continuous moves too
    assert zooms()[-1] == ("zoom", 100)
    core.auto_unzoom = False
    core.set_zoom(200).result(2)
    core.step(dpan=5).result(2)
    assert zooms()[-1] == ("zoom", 200)



def test_tour_visits_in_order_and_cancels(core):
    seen = []
    assert core.tour([(-10, 0), (10, 5)], dwell_s=0.05, rounds=2, on_stop=seen.append).result(5) is True
    assert seen == [0, 1, 0, 1]
    fut = core.tour([(-10, 0), (10, 5)], dwell_s=5, duration=60)
    import time
    time.sleep(0.3)
    core.stop_routine()
    assert fut.result(2) is False
