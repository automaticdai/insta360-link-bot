"""Command-line control: python -m linkbot <command> ..."""
from __future__ import annotations

import argparse
import contextlib
import os
import json
import sys

from .camera import Composition, Feature, LinkCamera, LinkError, TrackSpeed, VideoMode, list_cameras

# Commands that move the gimbal: the Link 2 ignores these unless video is streaming.
WAKE_CMDS = {"nudge", "goto", "center", "sweep", "preset"}

DIRS = {"left": (-1, 0), "right": (1, 0), "up": (0, 1), "down": (0, -1)}


def _enum_arg(enum):
    names = [m.name.lower() for m in enum]

    def parse(s: str):
        try:
            return enum[s.upper().replace("-", "_")]
        except KeyError:
            raise argparse.ArgumentTypeError(f"choose from: {', '.join(names)}")

    parse.__name__ = enum.__name__
    return parse


def _onoff(s: str) -> bool:
    if s.lower() in ("on", "1", "true", "yes"):
        return True
    if s.lower() in ("off", "0", "false", "no"):
        return False
    raise argparse.ArgumentTypeError("use on/off")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="linkbot", description="Control an Insta360 Link camera via the official Link SDK.")
    p.add_argument("-d", "--device", type=int, default=0, help="camera index from 'list' (default 0)")
    p.add_argument("--no-wake", action="store_true",
                   help="don't auto-start a background video stream for gimbal commands")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list connected Insta360 cameras")

    for name, help_ in (("tui", "interactive terminal controller"),
                        ("gui", "Qt6 window: live video, device status, gimbal controls")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--size", default="1280x720", help="capture size WxH (default 1280x720)")
        s.add_argument("--fps", type=int, default=30)
        s.add_argument("--no-video", action="store_true", help="don't open the video stream")
        s.add_argument("--model", default=os.environ.get("LINKBOT_LLM_MODEL", "gemma4:12b"),
                       help="Ollama model for natural-language control (default gemma4:12b)")
        s.add_argument("--no-model", action="store_true", help="disable the language model")
        s.add_argument("--mic", default=None,
                       help="ALSA capture device for voice, e.g. hw:1 (default: the camera's mic)")
        s.add_argument("--no-mic", action="store_true", help="disable voice input")

    s = sub.add_parser("ask", help="one instruction to the local model, e.g. 'point at the door'")
    s.add_argument("instruction", nargs="+")
    s.add_argument("--model", default=os.environ.get("LINKBOT_LLM_MODEL", "gemma4:12b"))
    sub.add_parser("info", help="serial number, firmware, current state")

    s = sub.add_parser("nudge", help="move briefly in a direction")
    s.add_argument("direction", choices=DIRS)
    s.add_argument("-t", "--time", type=float, default=0.3, help="seconds (default 0.3)")
    s.add_argument("-s", "--speed", type=int, default=5, help="1..10 (default 5)")

    s = sub.add_parser("goto", help="absolute position in degrees")
    s.add_argument("pan", type=float)
    s.add_argument("tilt", type=float)

    sub.add_parser("center", help="pan=0, tilt=0")
    sub.add_parser("yes", help="nod like a head saying yes")
    sub.add_parser("no", help="shake like a head saying no")

    s = sub.add_parser("sweep", help="pan slowly back and forth")
    s.add_argument("--from", dest="start", type=float, default=-90.0, help="degrees (default -90)")
    s.add_argument("--to", dest="end", type=float, default=90.0, help="degrees (default 90)")
    s.add_argument("--leg", type=float, default=30.0, help="seconds per one-way pass (default 30)")
    s.add_argument("--duration", type=float, default=300.0, help="total seconds (default 300)")
    s.add_argument("--tilt", type=float, default=0.0, help="tilt held during sweep (default 0)")
    sub.add_parser("stop", help="stop any gimbal motion")
    sub.add_parser("position", help="print pan/tilt in degrees")

    s = sub.add_parser("zoom", help="get or set zoom (100 = 1x)")
    s.add_argument("value", type=int, nargs="?")

    s = sub.add_parser("mode", help="get or set video mode")
    s.add_argument("mode", type=_enum_arg(VideoMode), nargs="?",
                   help="normal|tracking|whiteboard|overhead|deskview|group|smart_whiteboard")

    s = sub.add_parser("track", help="AI tracking on/off")
    s.add_argument("state", type=_onoff)

    s = sub.add_parser("framing", help="tracking composition")
    s.add_argument("style", type=_enum_arg(Composition), nargs="?", help="head|half|full")

    s = sub.add_parser("track-speed", help="tracking speed")
    s.add_argument("speed", type=_enum_arg(TrackSpeed), nargs="?", help="fast|normal|slow")

    s = sub.add_parser("feature", help="get/set an SDK extended feature switch")
    s.add_argument("feature", type=_enum_arg(Feature), help=", ".join(f.name.lower() for f in Feature))
    s.add_argument("state", type=_onoff, nargs="?")

    s = sub.add_parser("privacy", help="privacy mode (gimbal faces down)")
    s.add_argument("state", type=_onoff, nargs="?")

    s = sub.add_parser("preset", help="go to a camera-stored preset")
    s.add_argument("id", type=int, nargs="?", help="omit to print the number of preset slots")
    return p


def _name(v):
    return v.name.lower() if hasattr(v, "name") else v


def run(args, cam_factory=LinkCamera, lister=list_cameras) -> int:
    if args.cmd == "list":
        cams = lister()
        if not cams:
            print("no Insta360 cameras found", file=sys.stderr)
            return 1
        for c in cams:
            print(f"[{c.index}] {c.name}  {c.model}  vid:pid={c.vendor_id:04x}:{c.product_id:04x}  /dev/video{c.video_index}")
        return 0

    if args.cmd in ("tui", "gui"):
        from .core import VideoConfig
        w, h = (int(x) for x in args.size.lower().split("x"))
        video = VideoConfig(width=w, height=h, fps=args.fps, enabled=not args.no_video)
        model = None if args.no_model else args.model
        if args.cmd == "tui":
            from . import tui
            return tui.run(args.device, video, model=model, mic="" if args.no_mic else args.mic)
        try:
            from . import gui
        except ImportError as e:
            print(f"error: the GUI needs PySide6 (pip install 'linkbot[gui]'): {e}", file=sys.stderr)
            return 2
        return gui.run(args.device, video, model=model, mic="" if args.no_mic else args.mic)

    if args.cmd == "ask":
        return _ask(args)

    if args.cmd in ("yes", "no"):
        # Gestures are timed sequences, so run them through the core (which also keeps the
        # stream open: the gimbal only moves while video is streaming).
        import time
        from .core import BotCore, VideoConfig
        with BotCore(args.device, VideoConfig(width=640, height=360)) as core:
            deadline = time.monotonic() + 10
            while not core.status.streaming and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(1.5)  # gimbal unparks after the stream starts
            (core.nod() if args.cmd == "yes" else core.shake()).result(10)
            time.sleep(0.5)
        return 0

    with cam_factory(args.device) as cam, contextlib.ExitStack() as stack:
        cmd = args.cmd
        if cmd in WAKE_CMDS and not getattr(args, "no_wake", False):
            stack.enter_context(cam.awake())
        if cmd == "info":
            info = cam.info()
            info["position_deg"] = cam.get_position()
            info["zoom"] = cam.get_zoom()
            info["mode"] = _name(cam.get_mode())
            print(json.dumps(info, indent=2))
        elif cmd == "nudge":
            pan, tilt = DIRS[args.direction]
            cam.nudge(pan, tilt, seconds=args.time, speed=args.speed)
        elif cmd == "goto":
            cam.set_position(args.pan, args.tilt)
        elif cmd == "center":
            cam.center()
        elif cmd == "sweep":
            try:
                legs = cam.sweep(args.start, args.end, args.leg, args.duration, args.tilt)
                print(f"sweep done: {legs} passes")
            finally:
                cam.center()
        elif cmd == "stop":
            cam.stop()
        elif cmd == "position":
            p, t = cam.get_position()
            print(f"pan={p:.2f} tilt={t:.2f}")
        elif cmd == "zoom":
            if args.value is None:
                print(cam.get_zoom())
            else:
                cam.set_zoom(args.value)
        elif cmd == "mode":
            if args.mode is None:
                print(_name(cam.get_mode()))
            else:
                cam.set_mode(args.mode)
        elif cmd == "track":
            cam.track(args.state)
        elif cmd == "framing":
            if args.style is None:
                print(_name(cam.get_composition()))
            else:
                cam.set_composition(args.style)
        elif cmd == "track-speed":
            if args.speed is None:
                print(_name(cam.get_track_speed()))
            else:
                cam.set_track_speed(args.speed)
        elif cmd == "feature":
            if args.state is None:
                print("on" if cam.get_feature(args.feature) else "off")
            else:
                cam.set_feature(args.feature, args.state)
        elif cmd == "privacy":
            if args.state is None:
                print("on" if cam.get_privacy() else "off")
            else:
                cam.set_privacy(args.state)
        elif cmd == "preset":
            if args.id is None:
                print(cam.preset_count())
            else:
                cam.goto_preset(args.id)
    return 0


def _ask(args) -> int:
    import time
    from .brain import Brain, OllamaClient
    from .core import BotCore, VideoConfig
    with BotCore(args.device, VideoConfig()) as core:
        brain = Brain(core, OllamaClient(model=args.model))
        brain.on_event(lambda kind, p: print(f"  -> {p}") if kind == "action" else None)
        deadline = time.monotonic() + 15
        while core.latest_frame is None and time.monotonic() < deadline:
            time.sleep(0.1)
        print(f"loading {args.model}...", file=sys.stderr)
        brain.warm_up().result()
        turn = brain.ask(" ".join(args.instruction)).result()
        brain.close()
        if turn.error:
            print(f"error: {turn.error}", file=sys.stderr)
            return 2
        print(f"{args.model}: {turn.reply}  ({turn.seconds:.1f}s)")
        time.sleep(1.0)  # let the last move finish before the stream closes
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (LinkError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
