"""Unit tests for the Python layer against a fake native library (no hardware)."""
import ctypes as C

import pytest

from linkbot import camera as cam_mod
from linkbot.camera import Feature, LinkCamera, LinkError, VideoMode
from linkbot.cli import build_parser, run


def _deref(p):
    return C.cast(p, C.POINTER(C.c_int32)).contents if not hasattr(p, "_obj") else p._obj


class FakeLib:
    def __init__(self):
        self.calls = []
        self.pan, self.tilt, self.zoom, self.mode = 0, 0, 100, 0
        self.fail = None

    def lb_open(self, i):
        return 1 if i == 0 else None

    def lb_close(self, h):
        self.calls.append(("close",))

    def __getattr__(self, name):
        def fn(h, *args):
            self.calls.append((name, *[getattr(a, "_obj", a) for a in args]))
            if self.fail == name:
                return -2
            if name == "lb_set_pan_tilt":
                self.pan, self.tilt = args
            elif name == "lb_get_pan_tilt":
                args[0]._obj.value, args[1]._obj.value = self.pan, self.tilt
            elif name == "lb_get_zoom_range":
                args[0]._obj.min, args[0]._obj.max = 100, 400
            elif name == "lb_set_zoom":
                self.zoom = args[0]
            elif name == "lb_set_video_mode":
                self.mode = args[0]
            elif name == "lb_get_video_mode":
                args[0]._obj.value = self.mode
            elif name == "lb_get_status":
                args[0]._obj.value = 1
            elif name == "lb_get_feature":
                args[1]._obj.value = 1
            return 0
        return fn


@pytest.fixture
def lib():
    return FakeLib()


def test_position_round_trip_in_degrees(lib):
    with LinkCamera(lib=lib) as cam:
        cam.set_position(10.5, -20)
        assert (lib.pan, lib.tilt) == (37800, -72000)
        assert cam.get_position() == (10.5, -20.0)
    assert lib.calls[-1] == ("close",)


def test_zoom_is_clamped(lib):
    with LinkCamera(lib=lib) as cam:
        cam.set_zoom(1000)
        assert lib.zoom == 400
        cam.set_zoom(10)
        assert lib.zoom == 100


def test_move_validates_and_stop_sends_zero(lib):
    with LinkCamera(lib=lib) as cam:
        with pytest.raises(ValueError):
            cam.move(pan=2)
        with pytest.raises(ValueError):
            cam.move(pan=1, speed=11)
        cam.move(pan=-1, tilt=1, speed=3)
        cam.stop()
    assert ("lb_move", -1, 3, 1, 3) in lib.calls
    assert ("lb_move", 0, 1, 0, 1) in lib.calls


def test_nudge_stops_even_if_interrupted(lib, monkeypatch):
    def boom(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(cam_mod.time, "sleep", boom)
    with LinkCamera(lib=lib) as cam, pytest.raises(KeyboardInterrupt):
        cam.nudge(pan=1)
    assert ("lb_move", 0, 1, 0, 1) in lib.calls


def test_track_sets_mode(lib):
    with LinkCamera(lib=lib) as cam:
        cam.track(True)
        assert cam.get_mode() is VideoMode.TRACKING
        cam.track(False)
        assert cam.get_mode() is VideoMode.NORMAL


def test_feature_index_matches_sdk_enum(lib):
    with LinkCamera(lib=lib) as cam:
        cam.set_feature(Feature.HDR, True)
        assert cam.get_feature(Feature.AI) is True
    assert ("lb_set_feature", 2, 1) in lib.calls


def test_sdk_failure_raises(lib):
    lib.fail = "lb_set_zoom"
    with LinkCamera(lib=lib) as cam, pytest.raises(LinkError, match="rejected"):
        cam.set_zoom(200)


def test_open_missing_camera(lib):
    with pytest.raises(LinkError, match="no such camera"):
        LinkCamera(3, lib=lib)


def test_cli_dispatch(lib, capsys):
    factory = lambda i: LinkCamera(i, lib=lib)
    assert run(build_parser().parse_args(["mode", "overhead"]), cam_factory=factory) == 0
    assert lib.mode == VideoMode.OVERHEAD
    assert run(build_parser().parse_args(["goto", "5", "-3"]), cam_factory=factory) == 0
    assert (lib.pan, lib.tilt) == (18000, -10800)
    run(build_parser().parse_args(["mode"]), cam_factory=factory)
    assert capsys.readouterr().out.strip() == "overhead"


def test_cli_rejects_bad_enum():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["mode", "bogus"])


def test_sweep_steps_between_bounds(lib):
    now = [0.0]
    clock = lambda: now[0]
    def sleep(s):
        now[0] += s
    with LinkCamera(lib=lib) as cam:
        legs = cam.sweep(-90, 90, leg_seconds=18, duration=40, step_deg=1, clock=clock, sleep=sleep)
    pans = [c[1] / 3600 for c in lib.calls if c[0] == "lb_set_pan_tilt"]
    assert pans[0] == -90 and max(pans) == 90 and min(pans) == -90
    assert legs == 2
    assert all(abs(b - a) <= 1.0001 for a, b in zip(pans[1:], pans[2:]))


def test_awake_is_noop_when_already_streaming(lib, monkeypatch):
    monkeypatch.setattr(cam_mod.subprocess, "Popen", lambda *a, **k: pytest.fail("should not spawn"))
    with LinkCamera(lib=lib) as cam, cam.awake():
        cam.center()


def test_cli_wakes_for_gimbal_commands(lib):
    woke = []
    class Cam(LinkCamera):
        def awake(self):
            woke.append(True)
            return super().awake()
    factory = lambda i: Cam(i, lib=lib)
    run(build_parser().parse_args(["center"]), cam_factory=factory)
    run(build_parser().parse_args(["zoom", "200"]), cam_factory=factory)
    run(build_parser().parse_args(["--no-wake", "goto", "1", "1"]), cam_factory=factory)
    assert woke == [True]


def test_link2_absolute_axes_are_swapped(lib):
    with LinkCamera(lib=lib, swap_abs_axes=True) as cam:
        cam.set_position(10, -5)  # pan right 10, tilt down 5
        assert (lib.pan, lib.tilt) == (-5 * 3600, 10 * 3600)  # SDK slots: (tilt, pan)
        assert cam.get_position() == (10.0, -5.0)


def test_link2_relative_tilt_is_inverted(lib):
    with LinkCamera(lib=lib) as cam:
        cam.invert_rel_tilt = True
        cam.move(pan=1, tilt=1, speed=4)
    assert ("lb_move", 1, 4, -1, 4) in lib.calls
