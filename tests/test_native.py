"""Smoke tests against the real built shim + Insta360 SDK. Skipped if not built."""
import ctypes as C

import pytest

from linkbot import _native, list_cameras
from linkbot.cli import main

try:
    LIB = _native.load()
except OSError:
    LIB = None

pytestmark = pytest.mark.skipif(LIB is None, reason="liblinkbot.so not built")


def test_list_does_not_crash():
    cams = list_cameras(LIB)
    assert isinstance(cams, list)


def test_null_handle_is_rejected():
    assert LIB.lb_set_zoom(None, 100) == -1
    assert LIB.lb_move(None, 0, 1, 0, 1) == -1
    LIB.lb_close(None)


def test_bad_index_returns_null():
    assert not LIB.lb_open(-1)
    assert not LIB.lb_open(999)


def test_list_rejects_bad_args():
    assert LIB.lb_list(None, 5) == -1
    assert LIB.lb_list(None, 0) >= 0


@pytest.mark.skipif(LIB is not None and not list_cameras(LIB), reason="no camera attached")
def test_hardware_info():
    assert main(["info"]) == 0
