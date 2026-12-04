# insta360-link-bot

Control an Insta360 Link / Link 2 / Link 2 Pro webcam from Python or the shell, using
Insta360's official [Link SDK](https://github.com/Insta360Develop/Link-SDK).

The SDK is a closed C++ library (`libUVCCamera.so`) that talks to the camera directly over
UVC. The Insta360 Link Controller app does not need to be running. This repo adds:

- `native/linkbot.{h,cpp}`: a small `extern "C"` shim over the SDK's C++ classes
  (stable ABI, exceptions caught, error codes instead of `bool`).
- `linkbot/`: a Python package (ctypes) with a `LinkCamera` class and a `linkbot` CLI.

The SDK is **not** vendored, because it ships without a licence. `scripts/fetch_sdk.sh` clones it at a pinned commit.

## Build (Linux x86-64)

```bash
./scripts/fetch_sdk.sh                       # -> third_party/Link-SDK
cmake -S . -B build && cmake --build build
cmake --install build                        # copies .so files into linkbot/_lib/
pip install -e .                             # optional; gives the `linkbot` command
```

The camera must appear as `/dev/videoN` and your user needs access (e.g. the `video` group).

### WSL2

WSL2 does not see USB devices by default. From an **admin** PowerShell on Windows
([usbipd-win](https://github.com/dorssel/usbipd-win)):

```powershell
usbipd list                      # find the Insta360 Link (VID 2e1a)
usbipd bind --busid <BUSID>
usbipd attach --wsl --busid <BUSID>
```

Then, inside WSL, `sudo modprobe uvcvideo` and check that `ls /dev/video*` shows the camera.
Recent WSL kernels ship `uvcvideo` as a module. Attaching the camera to WSL detaches it from
Windows, so video apps there lose it until you run `usbipd detach`.

## Interfaces

```bash
python -m linkbot gui     # Qt6 window: live video, device status, gimbal/zoom/AI controls
python -m linkbot tui     # terminal UI: status panel + keyboard control
```

Both take `--size 1920x1080`, `--fps 30` and `--no-video`. The GUI needs PySide6
(`pip install -e '.[gui]'`). On WSL it uses WSLg.

**GUI:** hold the arrow keys (or a wedge of the aiming dial) to move. `Y`/`N` nod or shake. `R` (or the Reset button) resets: straight ahead, zoom 1x, tracking off. Drag the pan/tilt/zoom
sliders for absolute positions. `c` centres, `t` toggles AI tracking, `+`/`-` zoom, and
space/Esc (or the Stop button) stops everything: motion, gestures, sweeps and the model's current instruction.
**TUI:** arrows/hjkl step the gimbal, `[` `]` change the step size, `+ -` zoom, `c` centres, `x` resets,
`t` tracking, `m` cycles modes, `f` cycles framing, `p` privacy, `1-9` presets, space/`s`
stops everything, `q` quits.

## Natural-language control (local Gemma)

A local vision-language model sees the live frame and drives the camera through tool calls
(`linkbot/brain.py`). The default is Gemma 4 12B served by Ollama on localhost. Nothing
leaves the machine.

```bash
# one-time: Ollama without sudo, into ~/.local (see https://docs.ollama.com/linux)
curl -fsSL -o /tmp/ollama.tar.zst https://ollama.com/download/ollama-linux-amd64.tar.zst
# extract bin/ and lib/ into ~/.local (needs zstd; or decompress with python's zstandard)
ollama serve &               # http://127.0.0.1:11434
ollama pull gemma4:12b       # ~8 GB, Q4_K_M; vision, audio, tools

python -m linkbot gui                      # command bar under the video
python -m linkbot ask "point at the door"  # one-shot from the shell
```

In the TUI, press `a` to type an instruction. Use `--model` to pick another Ollama model, or
`--no-model` to turn the model off. `LINKBOT_LLM_HOST` points at a different Ollama server.

- **Voice:** hold **Hold to talk** (or hold `V`) in the GUI, speak, and let go. In the TUI,
  press `v`, speak, and press `v` again. The recording goes to the same Gemma model for
  speech-to-text: Ollama takes audio in the `images` field. The text then goes in like a
  typed instruction and shows in the log as "You (voice): …". Saying "stop" stops at once.
  The default microphone is the Link's own, found by USB vendor ID through ALSA. Use
  `--mic hw:N` for another ALSA device or `--no-mic` to turn voice off. The mic stays open
  while the app runs so the first word isn't clipped. Between presses it keeps only the
  last 0.5 s, in memory, and nothing is saved to disk.
- **Tools:** `look_at(x, y)` (centre on an image point; code converts to angles using FOV and
  zoom), `turn`, `aim`, `center`, `zoom`, `set_tracking`, `set_framing`, `set_mode`,
  `set_privacy`, `look`, `reset`, `focus(x, y, amount)`, `visit(targets, seconds_each, focus, rounds | until_stopped)`,
  `keep_going(every_seconds)`, `finish`, `nod_yes(times | seconds)`, `shake_no(times | seconds)`,
  `sweep(from_pan, to_pan, seconds_per_pass, passes | total_seconds)`, `wait(seconds)`, `stop`.
- **Reset and focus:** "reset" puts the camera straight ahead at 1x zoom and turns tracking
  off. "focus on the mug" centres the mug and zooms in a little (1.5x the current zoom by
  default). Saying "focus" again zooms in further.
- **Long tasks:**
  - *Sequences* ("look left, nod, look right, then reset"): after each move the model gets a
    fresh image and a reminder of the whole instruction, and carries on with the next step.
  - *One after another* ("look at the black objects one after another"): `visit` takes every
    target from one image, turns them into absolute aims, and tours them, pausing at each
    (optionally zoomed in, repeated, or until stopped).
  - *Until I say stop*: nods, shakes, sweeps and tours take `until_stopped` (capped at 30
    minutes). For tasks that need watching ("tell me when someone comes in", "keep the cup in
    the middle"), the model calls `keep_going` and gets a new image every few seconds until it
    calls `finish` or you stop it. Its updates appear in the log.
  - *Stop*: "stop", "ok stop", "that's enough" and the like stop everything at once, without
    waiting for the model. Any other new instruction also interrupts the current one.
- **Zoom follows focus:** any move that turns the camera away (model, arrows, dial, sliders,
  sweeps) zooms back out to 1x first. Moves the model makes in the same instruction that
  zoomed or focused keep the zoom, so it can fine-tune its aim. Nods, shakes and presets
  keep the zoom too. Set `BotCore.auto_unzoom = False` to turn this off.
- **Repetition and timing:** "nod 5 times", "shake your head for 5 seconds", "scan the room
  for 20 seconds" and "look left, wait 3 seconds, then look right" all work. Routines are
  capped at 10 minutes. A new instruction interrupts the one in progress, so "stop" or "look
  at the door" cuts a long sweep short straight away.
- **Verification:** after any move, the brain sends the model a fresh frame before it
  replies. Its answer therefore describes what the camera actually shows.
- **Speed:** about 1–5 s per instruction on an RTX 5080 once the model is loaded. The first
  load after Ollama starts takes about 90 s. The GUI warms the model in the background, and
  it stays loaded for 30 minutes.

## Expressive gestures and routines

`nod()` ("yes": tilt down/up) and `shake()` ("no": pan left/right) move around the current
aim and return to it: ±12° and ±15°, two cycles by default (about 0.9 s). Pass `cycles=N` or
`duration=seconds` to repeat. `sweep(start, end, pass_s, passes=|duration=)` pans slowly back
and forth. Only one routine runs at a time: starting another cancels the first, and
`stop_routine()` cancels it. Each returns a Future that resolves to True if it completed and
False if it was cancelled. Measured from video, the gimbal
reaches the full amplitude on every swing. Trigger them with GUI buttons or `Y`/`N`, TUI
`y`/`n`, `python -m linkbot yes|no`, or the model's `nod_yes`/`shake_no` tools. The model uses
them to answer yes/no questions.

## Architecture (for the gesture / voice bot)

```
 frontends (TUI, Qt) ─┐                         ┌─> status listeners  (~2 Hz)
 gesture / voice  ────┼─> BotCore command API ─> worker thread ─> Link SDK (libUVCCamera.so)
                      │                         └─> event listeners   (errors, info)
 FrameSource (ffmpeg, MJPEG passthrough) ───────────> frame listeners  (JPEG bytes, ~30 fps)
```

`linkbot.core.BotCore` is the single owner of the camera. Every frontend, and every future
perception module, goes through it:

```python
from linkbot.core import BotCore, VideoConfig

with BotCore(0, VideoConfig(width=1280, height=720)) as bot:
    bot.on_frame(lambda jpeg, ts: detector.submit(jpeg))   # e.g. gesture model input
    bot.on_status(lambda st: print(st.pan, st.tilt, st.mode))
    bot.goto(20, 5)          # thread-safe; returns a Future
    bot.step(dpan=-10)
    bot.set_tracking(True)
```

- SDK calls run on one worker thread. The SDK documents no thread safety, so the core keeps
  them on one thread to be safe.
- Listeners run on core threads. Do heavy work (model inference) on your own thread or
  queue, and marshal to the UI thread in GUIs (see `CoreBridge` in `gui.py`).
- Frames arrive as JPEG bytes. Decode them where needed, e.g. with OpenCV or PIL.
- The open video stream keeps the gimbal awake.

## CLI

```bash
python -m linkbot list                 # discovered cameras
python -m linkbot info                 # serial, firmware, position, zoom, mode
python -m linkbot nudge left -t 0.5    # move briefly (speed 1..10 with -s)
python -m linkbot goto 30 -10          # absolute pan/tilt in degrees
python -m linkbot center
python -m linkbot sweep --from -90 --to 90 --leg 30 --duration 300   # slow pan back and forth
python -m linkbot zoom 200             # 100 = 1x
python -m linkbot track on             # AI tracking (VideoMode AutoComposition)
python -m linkbot framing half         # head | half | full
python -m linkbot track-speed slow
python -m linkbot mode deskview        # normal|tracking|whiteboard|overhead|deskview|group|smart_whiteboard
python -m linkbot feature hdr on       # any SDK ExtendFuction switch
python -m linkbot privacy on
python -m linkbot preset 1             # go to a preset stored on the camera
```

## Python

```python
from linkbot import LinkCamera, VideoMode, Composition

with LinkCamera(0) as cam:
    print(cam.info())
    cam.set_position(20, 5)            # degrees
    cam.set_zoom(150)
    cam.set_composition(Composition.HALF)
    cam.set_mode(VideoMode.TRACKING)
```

## Notes and caveats

- **The gimbal only moves while video is streaming.** With no stream the Link 2 stays parked
  and silently ignores motion commands, even though the SDK reports success. `tui`/`gui` stream
  continuously. One-shot CLI motion commands start a throwaway `ffmpeg` capture unless an app
  is already streaming (`--no-wake` disables this).
- **Link 2 absolute axes are swapped in the SDK.** `SetPanTiltAbsolute` and
  `GetPanTiltAbsoluteValue` take (tilt, pan) on the Link 2 family. `LinkCamera` corrects for
  this, so +pan is right and +tilt is up everywhere in this package. This was verified on
  0x4c04 with firmware v3.3.0.8. Override with `LINKBOT_SWAP_AXES=0/1`. Relative moves are not
  swapped.
- The SDK logs heavily to stdout. Those logs go to `~/.cache/linkbot/sdk.log`, or set
  `LINKBOT_SDK_LOG=-` to keep them on stdout.
- Each camera has two `/dev/video*` nodes, video and metadata. `list` shows only the
  controllable one.
- Pan/tilt use the SDK's extension controller in units of 3600 per degree, as in the
  SDK demo. The header documents pan −145..145° and tilt −45..90°.
- The SDK names product IDs but not models. Here 0x4c04 is labelled Link 2 and 0x4c06
  Link 2 Pro, based on community reports. Check `linkbot list` on your device.
- `set_mode` reads the current mode's auxiliary data first and passes it back, because the
  SDK requires that for whiteboard calibration.
- The Linux SDK cannot do firmware upgrades, hot-plug notifications or log download.

## Tests

```bash
python -m pytest -q
```

`tests/test_camera.py` runs the Python layer against a fake library. `tests/test_native.py`
loads the real shim and SDK. Its hardware test is skipped when no camera is attached.
