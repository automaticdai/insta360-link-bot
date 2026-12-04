"""ctypes bindings for liblinkbot.so (native/linkbot.h)."""
from __future__ import annotations

import ctypes as C
import os
from pathlib import Path

LB_STR = 128

ERRORS = {
    -1: "invalid argument",
    -2: "camera rejected the command (SDK returned false)",
    -3: "no such camera",
    -4: "exception inside the Insta360 SDK",
}


class Device(C.Structure):
    _fields_ = [
        ("vendor_id", C.c_uint16),
        ("product_id", C.c_uint16),
        ("video_index", C.c_int),
        ("location_id", C.c_uint32),
        ("friendly_name", C.c_char * LB_STR),
        ("display_name", C.c_char * LB_STR),
    ]


class Info(C.Structure):
    _fields_ = [
        ("serial", C.c_char * LB_STR),
        ("camera_type", C.c_char * LB_STR),
        ("host_firmware", C.c_char * LB_STR),
        ("ptz_firmware", C.c_int32),
        ("host_hardware", C.c_int32),
        ("ptz_hardware", C.c_int8),
        ("device_type", C.c_int8),
    ]


class Format(C.Structure):
    _fields_ = [("width", C.c_int), ("height", C.c_int), ("fps", C.c_int)]


class Range(C.Structure):
    _fields_ = [(n, C.c_long) for n in ("min", "max", "step", "def_", "cur")]


_SIGNATURES = {
    "lb_list": [C.POINTER(Device), C.c_int],
    "lb_get_info": [C.c_void_p, C.POINTER(Info)],
    "lb_get_status": [C.c_void_p, C.POINTER(C.c_int), C.POINTER(C.c_int), C.POINTER(C.c_int)],
    "lb_media_formats": [C.c_void_p, C.POINTER(Format), C.c_int],
    "lb_move": [C.c_void_p, C.c_int, C.c_int, C.c_int, C.c_int],
    "lb_get_pan_tilt": [C.c_void_p, C.POINTER(C.c_int32), C.POINTER(C.c_int32)],
    "lb_set_pan_tilt": [C.c_void_p, C.c_int32, C.c_int32],
    "lb_get_zoom_range": [C.c_void_p, C.POINTER(Range)],
    "lb_get_zoom": [C.c_void_p, C.POINTER(C.c_long)],
    "lb_set_zoom": [C.c_void_p, C.c_long],
    "lb_get_video_mode": [C.c_void_p, C.POINTER(C.c_int), C.POINTER(C.c_int)],
    "lb_set_video_mode": [C.c_void_p, C.c_int],
    "lb_get_composition": [C.c_void_p, C.POINTER(C.c_int)],
    "lb_set_composition": [C.c_void_p, C.c_int],
    "lb_get_track_speed": [C.c_void_p, C.POINTER(C.c_int)],
    "lb_set_track_speed": [C.c_void_p, C.c_int],
    "lb_get_feature": [C.c_void_p, C.c_int, C.POINTER(C.c_int)],
    "lb_set_feature": [C.c_void_p, C.c_int, C.c_int],
    "lb_get_privacy": [C.c_void_p, C.POINTER(C.c_int)],
    "lb_set_privacy": [C.c_void_p, C.c_int],
    "lb_preset_count": [C.c_void_p, C.POINTER(C.c_int)],
    "lb_preset_goto": [C.c_void_p, C.c_int],
}


def _default_path() -> Path:
    env = os.environ.get("LINKBOT_LIB")
    if env:
        return Path(env)
    return Path(__file__).parent / "_lib" / "liblinkbot.so"


def load(path: str | os.PathLike | None = None) -> C.CDLL:
    p = Path(path) if path else _default_path()
    if not p.exists():
        raise OSError(
            f"{p} not found. Build it first: scripts/fetch_sdk.sh && "
            "cmake -S . -B build && cmake --build build && cmake --install build"
        )
    lib = C.CDLL(str(p))
    for name, args in _SIGNATURES.items():
        fn = getattr(lib, name)
        fn.argtypes = args
        fn.restype = C.c_int
    lib.lb_set_log_file.argtypes = [C.c_char_p]
    lib.lb_set_log_file.restype = C.c_int
    log = os.environ.get("LINKBOT_SDK_LOG", str(Path.home() / ".cache" / "linkbot" / "sdk.log"))
    if log != "-":  # "-" keeps the SDK's chatter on stdout
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        lib.lb_set_log_file(log.encode())
    lib.lb_open.argtypes = [C.c_int]
    lib.lb_open.restype = C.c_void_p
    lib.lb_close.argtypes = [C.c_void_p]
    lib.lb_close.restype = None
    return lib
