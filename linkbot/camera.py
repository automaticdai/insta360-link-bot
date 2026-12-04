"""High-level Python API for the Insta360 Link / Link 2 family, via the official Link SDK."""
from __future__ import annotations

import contextlib
import ctypes as C
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from enum import IntEnum

from . import _native

UNITS_PER_DEGREE = 3600  # SDK extension pan/tilt units (see SDK demo kExtPanTiltUnitsPerDegree)

INSTA360_VID = 0x2E1A
# Product IDs as named in the SDK's uvc_common.h. The SDK does not map them to
# marketing names; observed: 0x4c01 = Link, 0x4c04 = Link 2, 0x4c06 = Link 2 Pro.
PRODUCT_IDS = {
    0x4C01: "Link",
    0x4C02: "Lovense",
    0x4C03: "PUC2 host",
    0x4C04: "Link 2 (PUC2)",
    0x4C05: "PUC3 host",
    0x4C06: "Link 2 Pro (PUC3)",
}


# On these models the SDK's extension SetPanTiltAbsolute/GetPanTiltAbsoluteValue take
# (tilt, pan), not (pan, tilt) as documented. Verified on hardware for 0x4c04 (Link 2,
# fw v3.3.0.8): first arg moved the view vertically, and the privacy park position (down)
# reads back in the first slot. Relative moves are NOT swapped. Override: LINKBOT_SWAP_AXES=0/1.
# On the same models, relative tilt direction is inverted (ClockwiseMove tilts DOWN; verified on
# 0x4c04 by readback). Relative pan is as documented (ClockwiseMove pans right).
SWAPPED_ABS_AXES_PIDS = {0x4C03, 0x4C04, 0x4C05, 0x4C06}


class LinkError(RuntimeError):
    def __init__(self, op: str, code: int):
        super().__init__(f"{op}: {_native.ERRORS.get(code, f'error {code}')}")
        self.code = code


class VideoMode(IntEnum):
    NORMAL = 0x00
    TRACKING = 0x01  # SDK: AutoComposition (single-person AI tracking)
    WHITEBOARD = 0x04
    OVERHEAD = 0x05  # SDK: Craneshot
    DESKVIEW = 0x06
    GROUP = 0x07  # SDK: AutoFraming (multi-person)
    SMART_WHITEBOARD = 0x08


class Composition(IntEnum):
    HEAD = 1
    HALF = 2
    FULL = 3


class TrackSpeed(IntEnum):
    FAST = 0
    NORMAL = 1
    SLOW = 2


class Feature(IntEnum):
    """Index into the SDK's ExtendFuction enum (order matters)."""

    AI_ZOOM = 0
    AUTOFOCUS = 1
    HDR = 2
    MIRROR = 3
    AI = 4  # AI / gesture master switch
    VERTICAL_SCREEN = 5
    STARTUP_SETTING = 6
    SINGLE_TAP_TRACKING = 7
    TOUCH_TRACKING = 8
    SMART_ADJUSTMENT = 9
    FORCED_VERTICAL = 10
    EXTREME_PRIVACY = 11
    MIRROR_VERTICAL = 12
    LOW_RESOLUTION = 13
    TRACK_FORBIDDEN_AREA = 14
    AUDIO_SYSTEM_VOLUME = 15


@dataclass(frozen=True)
class DeviceEntry:
    index: int
    vendor_id: int
    product_id: int
    video_index: int
    name: str

    @property
    def model(self) -> str:
        return PRODUCT_IDS.get(self.product_id, f"unknown pid 0x{self.product_id:04x}")


def _lib(lib=None):
    return lib if lib is not None else _native.load()


def list_cameras(lib=None) -> list[DeviceEntry]:
    lib = _lib(lib)
    buf = (_native.Device * 16)()
    n = lib.lb_list(buf, len(buf))
    if n < 0:
        raise LinkError("list", n)
    # Each camera exposes two V4L2 nodes (video + metadata) with the same USB location;
    # only the first accepts control commands, so keep one entry per physical device.
    # `index` stays the SDK list index, which is what LinkCamera(index) opens.
    seen, out = set(), []
    for i, d in enumerate(buf[: min(n, len(buf))]):
        key = (d.location_id, d.vendor_id, d.product_id)
        if key in seen:
            continue
        seen.add(key)
        out.append(DeviceEntry(i, d.vendor_id, d.product_id, d.video_index,
                               (d.friendly_name or d.display_name).decode(errors="replace").strip()))
    return out


class LinkCamera:
    """One open camera. Use as a context manager, or call close()."""

    def __init__(self, index: int = 0, lib=None, swap_abs_axes: bool | None = None):
        self._lib = _lib(lib)
        self._video_index = index
        self.product_id = 0
        if lib is None:
            cams = {c.index: c for c in list_cameras(self._lib)}
            if index in cams:
                self._video_index = cams[index].video_index
                self.product_id = cams[index].product_id
        if swap_abs_axes is None:
            env = os.environ.get("LINKBOT_SWAP_AXES")
            swap_abs_axes = env == "1" if env in ("0", "1") else self.product_id in SWAPPED_ABS_AXES_PIDS
        self.swap_abs_axes = swap_abs_axes
        self.invert_rel_tilt = self.product_id in SWAPPED_ABS_AXES_PIDS
        self._h = self._lib.lb_open(index)
        if not self._h:
            raise LinkError(f"open camera #{index}", -3)

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        if self._h:
            self._lib.lb_close(self._h)
            self._h = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _call(self, op: str, name: str, *args) -> None:
        if not self._h:
            raise LinkError(op, -1)
        rc = getattr(self._lib, name)(self._h, *args)
        if rc != 0:
            raise LinkError(op, rc)

    def _get_int(self, op: str, name: str, *args) -> int:
        out = C.c_int()
        self._call(op, name, *args, C.byref(out))
        return out.value

    # -- info --------------------------------------------------------------
    def info(self) -> dict:
        i = _native.Info()
        self._call("info", "lb_get_info", C.byref(i))
        return {
            "serial": i.serial.decode(errors="replace"),
            "camera_type": i.camera_type.decode(errors="replace"),
            "host_firmware": i.host_firmware.decode(errors="replace"),
            "ptz_firmware": i.ptz_firmware,
            "host_hardware": i.host_hardware,
            "ptz_hardware": i.ptz_hardware,
            "device_type": i.device_type,
        }

    def device_status(self) -> dict:
        s, cpu, sensor = C.c_int(), C.c_int(), C.c_int()
        self._call("status", "lb_get_status", C.byref(s), C.byref(cpu), C.byref(sensor))
        return {"streaming": bool(s.value), "cpu_temp": cpu.value, "sensor_temp": sensor.value}

    def is_streaming(self) -> bool:
        return self.device_status()["streaming"]

    @contextlib.contextmanager
    def awake(self, video_device: str | None = None, timeout: float = 10.0, settle: float = 1.5):
        """Keep the camera awake for the duration of the block.

        The Link 2 parks its gimbal and ignores motion commands unless a host app has the
        video stream open. If nothing is streaming, run a throwaway ffmpeg capture.
        """
        if self.is_streaming():
            yield
            return
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise LinkError("wake: no app is streaming and ffmpeg is not installed", -1)
        dev = video_device or f"/dev/video{self._video_index}"
        proc = subprocess.Popen(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "v4l2", "-i", dev, "-f", "null", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + timeout
            while not self.is_streaming():
                if proc.poll() is not None:
                    raise LinkError(f"wake: ffmpeg exited ({proc.returncode}) reading {dev}", -1)
                if time.monotonic() > deadline:
                    raise LinkError("wake: camera did not report streaming", -1)
                time.sleep(0.2)
            time.sleep(settle)  # gimbal unparks after the stream starts
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def media_formats(self) -> list[tuple[int, int, int]]:
        """Unique (width, height, fps) capture formats, largest and fastest first.

        The SDK lists each format once per codec (MJPEG and H.264); duplicates are merged.
        """
        buf = (_native.Format * 128)()
        n = self._lib.lb_media_formats(self._h, buf, len(buf))
        if n < 0:
            raise LinkError("media formats", n)
        fmts = {(f.width, f.height, f.fps) for f in buf[: min(n, len(buf))]}
        return sorted(fmts, key=lambda f: (f[0] * f[1], f[0], f[2]), reverse=True)

    # -- gimbal ------------------------------------------------------------
    def move(self, pan: int = 0, tilt: int = 0, speed: int = 5, tilt_speed: int | None = None) -> None:
        """Start continuous motion. pan/tilt: -1, 0, +1 (+pan = right, +tilt = up). speed 1..10.

        Call stop() to halt.
        """
        for v in (pan, tilt):
            if v not in (-1, 0, 1):
                raise ValueError("pan/tilt direction must be -1, 0 or 1")
        ts = speed if tilt_speed is None else tilt_speed
        for s in (speed, ts):
            if not 1 <= s <= 10:
                raise ValueError("speed must be 1..10")
        if self.invert_rel_tilt:
            tilt = -tilt
        self._call("move", "lb_move", pan, speed, tilt, ts)

    def stop(self) -> None:
        self._call("stop", "lb_move", 0, 1, 0, 1)

    def nudge(self, pan: int = 0, tilt: int = 0, seconds: float = 0.3, speed: int = 5) -> None:
        """Move for a short time, then stop."""
        self.move(pan, tilt, speed)
        try:
            time.sleep(seconds)
        finally:
            self.stop()

    def get_position(self) -> tuple[float, float]:
        """Current (pan, tilt) in degrees."""
        a, b = C.c_int32(), C.c_int32()
        self._call("get position", "lb_get_pan_tilt", C.byref(a), C.byref(b))
        p, t = (b.value, a.value) if self.swap_abs_axes else (a.value, b.value)
        return p / UNITS_PER_DEGREE, t / UNITS_PER_DEGREE

    def set_position(self, pan_deg: float, tilt_deg: float) -> None:
        """Absolute gimbal position in degrees: +pan = right, +tilt = up.

        SDK header range: pan -145..145, tilt -45..90. Only valid while the camera is awake.
        """
        p, t = round(pan_deg * UNITS_PER_DEGREE), round(tilt_deg * UNITS_PER_DEGREE)
        self._call("set position", "lb_set_pan_tilt", *((t, p) if self.swap_abs_axes else (p, t)))

    def center(self) -> None:
        self.set_position(0, 0)

    def sweep(self, start: float = -90, end: float = 90, leg_seconds: float = 30,
              duration: float = 300, tilt: float = 0, step_deg: float = 1.0,
              clock=time.monotonic, sleep=time.sleep) -> int:
        """Pan back and forth between start and end for `duration` seconds.

        Steps the commanded position in `step_deg` increments so the motion is slow and even.
        Steps are scheduled against absolute times so command latency doesn't accumulate.
        Returns legs completed. The camera must be awake (video streaming) to move.
        """
        if leg_seconds <= 0 or duration <= 0 or step_deg <= 0 or start == end:
            raise ValueError("leg_seconds, duration, step_deg must be > 0 and start != end")
        steps = max(1, round(abs(end - start) / step_deg))
        dt = leg_seconds / steps
        self.set_position(start, tilt)
        sleep(2.0)  # let the gimbal reach the start point
        t0 = clock()
        t_end = t0 + duration
        a, b, legs, n = start, end, 0, 0
        while True:
            for k in range(1, steps + 1):
                n += 1
                wait = t0 + n * dt - clock()
                if t0 + n * dt > t_end:
                    return legs
                if wait > 0:
                    sleep(wait)
                self.set_position(a + (b - a) * k / steps, tilt)
            legs += 1
            a, b = b, a

    # -- zoom --------------------------------------------------------------
    def zoom_range(self) -> tuple[int, int]:
        r = _native.Range()
        self._call("zoom range", "lb_get_zoom_range", C.byref(r))
        return r.min, r.max

    def get_zoom(self) -> int:
        z = C.c_long()
        self._call("get zoom", "lb_get_zoom", C.byref(z))
        return z.value

    def set_zoom(self, value: int) -> None:
        """100 = 1x. Out-of-range values are clamped to the camera's reported range."""
        lo, hi = self.zoom_range()
        self._call("set zoom", "lb_set_zoom", max(lo, min(hi, int(value))))

    # -- modes & tracking --------------------------------------------------
    def get_mode(self) -> VideoMode | int:
        m = C.c_int()
        st = C.c_int()
        self._call("get mode", "lb_get_video_mode", C.byref(m), C.byref(st))
        try:
            return VideoMode(m.value)
        except ValueError:
            return m.value

    def set_mode(self, mode: VideoMode) -> None:
        self._call("set mode", "lb_set_video_mode", int(VideoMode(mode)))

    def track(self, on: bool = True) -> None:
        self.set_mode(VideoMode.TRACKING if on else VideoMode.NORMAL)

    def get_composition(self) -> Composition:
        return Composition(self._get_int("get composition", "lb_get_composition"))

    def set_composition(self, style: Composition) -> None:
        self._call("set composition", "lb_set_composition", int(Composition(style)))

    def get_track_speed(self) -> TrackSpeed:
        return TrackSpeed(self._get_int("get track speed", "lb_get_track_speed"))

    def set_track_speed(self, speed: TrackSpeed) -> None:
        self._call("set track speed", "lb_set_track_speed", int(TrackSpeed(speed)))

    def get_feature(self, feature: Feature) -> bool:
        return bool(self._get_int("get feature", "lb_get_feature", int(Feature(feature))))

    def set_feature(self, feature: Feature, on: bool) -> None:
        self._call("set feature", "lb_set_feature", int(Feature(feature)), int(bool(on)))

    def get_privacy(self) -> bool:
        return bool(self._get_int("get privacy", "lb_get_privacy"))

    def set_privacy(self, on: bool) -> None:
        self._call("set privacy", "lb_set_privacy", int(bool(on)))

    # -- presets -----------------------------------------------------------
    def preset_count(self) -> int:
        return self._get_int("preset count", "lb_preset_count")

    def goto_preset(self, preset_id: int) -> None:
        self._call("goto preset", "lb_preset_goto", int(preset_id))
