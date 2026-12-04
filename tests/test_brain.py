"""Brain tool loop against a scripted fake model and the fake camera."""
import pytest

from linkbot.brain import Brain, LLMError
from linkbot.camera import VideoMode
from tests.test_core import core  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def no_settle(monkeypatch):
    monkeypatch.setattr(Brain, "SETTLE_S", 0.0)


class ScriptedClient:
    model = "fake-gemma"

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def chat(self, messages, tools=None):
        self.requests.append([dict(m) for m in messages])
        if not self.replies:
            return {"content": "done"}
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def warm_up(self):
        pass


def call(name, **args):
    return {"function": {"name": name, "arguments": args}}


def test_look_at_converts_image_point_to_angles(core):  # noqa: F811
    core._frame(b"\xff\xd8jpg\xff\xd9", 0.0)
    client = ScriptedClient([{"content": "", "tool_calls": [call("look_at", x=0.75, y=0.25)]},
                             {"content": "Pointed at the door."}])
    b = Brain(core, client, hfov=80, vfov=40)
    turn = b.ask("point at the door").result(5)
    # x 0.75 -> +20 deg pan (quarter of 80), y 0.25 -> +10 deg tilt
    assert ("goto", 20.0, 10.0) in core.cams[0].calls
    assert turn.reply == "Pointed at the door." and turn.actions and turn.error is None
    first = client.requests[0][-1]
    assert first["role"] == "user" and first["images"] and "Instruction: point at the door" in first["content"]
    b.close()


def test_look_at_accounts_for_zoom(core):  # noqa: F811
    core.set_zoom(200).result(2)
    client = ScriptedClient([{"tool_calls": [call("look_at", x=1.0, y=0.5)]}, {"content": "ok"}])
    b = Brain(core, client, hfov=80, vfov=40)
    b.ask("right edge").result(5)
    assert ("goto", 20.0, 0.0) in core.cams[0].calls  # 40 deg half-width / 2x zoom
    b.close()


def test_look_sends_fresh_image_and_multi_tool_rounds(core):  # noqa: F811
    core._frame(b"\xff\xd8a\xff\xd9", 0.0)
    client = ScriptedClient([
        {"tool_calls": [call("turn", pan=30), call("zoom", factor=2), call("look")]},
        {"tool_calls": [call("set_tracking", on=True)]},
        {"content": "Following you now."},
    ])
    b = Brain(core, client)
    b.SETTLE_S = 0
    turn = b.ask("follow me").result(5)
    calls = core.cams[0].calls
    assert ("goto", 30.0, 0.0) in calls and ("zoom", 200) in calls and ("mode", VideoMode.TRACKING) in calls
    second = client.requests[1]
    assert second[-1]["role"] == "user" and second[-1].get("images")  # fresh look attached
    assert [m["role"] for m in second[-5:-1]] == ["assistant", "tool", "tool", "tool"]
    assert turn.reply == "Following you now." and len(turn.actions) == 3
    b.close()


def test_bad_arguments_are_reported_to_model_not_raised(core):  # noqa: F811
    client = ScriptedClient([{"tool_calls": [call("set_mode", mode="disco"), call("nope")]},
                             {"content": "Sorry."}])
    b = Brain(core, client)
    turn = b.ask("party").result(5)
    tool_msgs = [m for m in client.requests[1] if m["role"] == "tool"]
    assert "bad arguments" in tool_msgs[0]["content"] and "unknown tool" in tool_msgs[1]["content"]
    assert turn.error is None
    b.close()


def test_model_errors_become_error_events(core):  # noqa: F811
    events = []
    b = Brain(core, ScriptedClient([LLMError("can't reach Ollama")]))
    b.on_event(lambda k, p: events.append(k))
    turn = b.ask("hi").result(5)
    assert turn.error and "reach Ollama" in turn.error and events[-1] == "error"
    b.close()


def test_history_is_text_only_and_bounded(core):  # noqa: F811
    client = ScriptedClient([])
    b = Brain(core, client)
    for i in range(7):
        b.ask(f"q{i}").result(5)
    hist = client.requests[-1][1:-1]
    assert len(hist) == 2 * b.HISTORY_TURNS
    assert all("images" not in m for m in hist)
    b.close()


def test_moving_triggers_automatic_check_before_reply(core):  # noqa: F811
    core._frame(b"\xff\xd8a\xff\xd9", 0.0)
    client = ScriptedClient([{"tool_calls": [call("zoom", factor=3)]},
                             {"content": "Zoomed in on the drone."}])
    b = Brain(core, client)
    b.ask("zoom on the drone").result(5)
    second = client.requests[1][-1]
    assert second["role"] == "user" and second.get("images") and "fresh image" in second["content"]
    b.close()


def test_auto_check_is_bounded(core):  # noqa: F811
    # a model that keeps moving forever: auto-checks stop after MAX_AUTO_LOOKS
    client = ScriptedClient([{"tool_calls": [call("turn", pan=5)]}] * 100)
    b = Brain(core, client)
    turn = b.ask("wander").result(10)
    after_look = [r for r in client.requests if "fresh image" in str(r[-1].get("content", ""))]
    assert len(after_look) == b.MAX_AUTO_LOOKS and len(client.requests) == b.MAX_ROUNDS
    assert "many steps" in turn.reply
    # long tasks keep a bounded context with a single image
    assert max(len(r) for r in client.requests) <= 3 + b.KEEP_TAIL
    assert all(sum("images" in m for m in r) <= 1 for r in client.requests)
    b.close()


def test_yes_no_tools_gesture(core):  # noqa: F811
    client = ScriptedClient([{"tool_calls": [call("nod_yes")]}, {"content": "Yes."},
                             {"tool_calls": [call("shake_no")]}, {"content": "No."}])
    b = Brain(core, client)
    assert b.ask("are you a camera?").result(5).actions == ["nodded yes 2 times"]
    assert b.ask("are you a cat?").result(5).actions == ["shook head no 2 times"]
    tilts = [c[2] for c in core.cams[0].calls if c[0] == "goto"]
    assert -12.0 in tilts and 12.0 in tilts  # the nod
    b.close()


def _gotos(core):
    return [c[1:] for c in core.cams[0].calls if c[0] == "goto"]


def test_nod_n_times(core, monkeypatch):  # noqa: F811
    client = ScriptedClient([{"tool_calls": [call("nod_yes", times=5)]}, {"content": "Nodded 5 times."}])
    b = Brain(core, client)
    turn = b.ask("nod five times").result(10)
    downs = [g for g in _gotos(core) if g == (0.0, -12.0)]
    assert len(downs) == 5 and turn.actions == ["nodded yes 5 times"]
    b.close()


def test_shake_for_duration(core):  # noqa: F811
    import time
    client = ScriptedClient([{"tool_calls": [call("shake_no", seconds=1.0)]}, {"content": "ok"}])
    b = Brain(core, client)
    t = time.monotonic()
    turn = b.ask("shake your head for a second").result(10)
    took = time.monotonic() - t
    lefts = [g for g in _gotos(core) if g == (-15.0, 0.0)]
    assert 0.9 <= took < 2.5 and len(lefts) >= 2  # ~0.44 s per shake cycle
    assert _gotos(core)[-1] == (0.0, 0.0) and turn.actions == ["shook head no for 1 s"]
    b.close()


def test_sweep_passes_and_wait_sequence(core):  # noqa: F811
    client = ScriptedClient([
        {"tool_calls": [call("sweep", from_pan=-10, to_pan=10, seconds_per_pass=2, passes=2),
                        call("wait", seconds=0.2), call("center")]},
        {"content": "Scanned the room."}])
    b = Brain(core, client)
    turn = b.ask("scan left and right once, pause, then look ahead").result(15)
    g = _gotos(core)
    i = g.index((-10.0, 0.0))
    assert (10.0, 0.0) in g[i:] and g[-1] == (0.0, 0.0)
    assert turn.actions == ["swept 2 passes", "waited 0 s", "centred (pan 0°, tilt 0°)"]
    b.close()


def test_new_instruction_interrupts_long_action(core):  # noqa: F811
    import time
    client = ScriptedClient([{"tool_calls": [call("sweep", total_seconds=60, seconds_per_pass=10)]},
                             {"tool_calls": [call("center")]}, {"content": "Centred."}])
    b = Brain(core, client)
    first = b.ask("patrol the room for a minute")
    time.sleep(0.8)
    assert b.busy
    t = time.monotonic()
    second = b.ask("stop and look ahead")
    t1 = first.result(5)
    assert time.monotonic() - t < 3 and "interrupted" in t1.actions[0] and t1.reply == "Stopped."
    assert second.result(5).reply == "Centred."
    b.close()


def test_stop_tool_and_wait_interrupt(core):  # noqa: F811
    import time
    client = ScriptedClient([{"tool_calls": [call("wait", seconds=100)]}, {"content": "x"}])
    b = Brain(core, client)
    fut = b.ask("wait a long time")
    time.sleep(0.3)
    t = time.monotonic()
    b.interrupt()
    turn = fut.result(3)
    assert time.monotonic() - t < 1 and "interrupted" in turn.actions[0]
    b.close()


def test_focus_centres_then_zooms_slightly(core):  # noqa: F811
    client = ScriptedClient([{"tool_calls": [call("focus", x=0.75, y=0.5)]}, {"content": "ok"},
                             {"tool_calls": [call("focus", x=0.5, y=0.5, amount=2)]}, {"content": "ok"}])
    b = Brain(core, client, hfov=80, vfov=40)
    b.ask("focus on the mug").result(5)
    calls = core.cams[0].calls
    assert calls.index(("goto", 20.0, 0.0)) < calls.index(("zoom", 150))
    turn = b.ask("focus more").result(5)
    assert ("zoom", 300) in calls and "zoom 3.0x" in turn.actions[0]
    b.close()


def test_reset_tool(core):  # noqa: F811
    core.goto(30, 10).result(2)
    core.set_zoom(250).result(2)
    client = ScriptedClient([{"tool_calls": [call("reset")]}, {"content": "Reset."}])
    b = Brain(core, client)
    b.ask("reset").result(5)
    assert core.cams[0].calls[-2:] == [("goto", 0.0, 0.0), ("zoom", 100)]
    b.close()


def test_focus_zoom_kept_for_refinement_then_released(core):  # noqa: F811
    client = ScriptedClient([
        {"tool_calls": [call("focus", x=0.5, y=0.5)]},
        {"tool_calls": [call("look_at", x=0.6, y=0.5)]},     # correcting after the auto-look
        {"content": "Focused on the mug."},
        {"tool_calls": [call("turn", pan=-30)]}, {"content": "Looking left."}])
    b = Brain(core, client, hfov=80, vfov=40)
    b.ask("focus on the mug").result(5)
    assert core.status.zoom == 150
    b.ask("look left").result(5)
    assert core.status.zoom == 100
    b.close()



def test_multi_step_continues_after_each_look(core):  # noqa: F811
    client = ScriptedClient([
        {"tool_calls": [call("aim", pan=-30, tilt=0)]},
        {"tool_calls": [call("nod_yes", times=1)]},          # continues after the fresh image
        {"tool_calls": [call("aim", pan=30, tilt=0)]},
        {"content": "Looked left, nodded, then looked right."}])
    b = Brain(core, client)
    turn = b.ask("look left, nod, then look right").result(10)
    assert turn.actions == ["aimed at pan -30°, tilt 0°", "nodded yes 1 times", "aimed at pan 30°, tilt 0°"]
    prompt = client.requests[1][-1]["content"]
    assert "look left, nod, then look right" in prompt and "next one" in prompt
    b.close()


def test_visit_tours_targets_from_one_image(core):  # noqa: F811
    events = []
    client = ScriptedClient([
        {"tool_calls": [call("visit", targets=[{"x": 0.25, "y": 0.5, "label": "black mug"},
                                               {"x": 0.75, "y": 0.5, "label": "black bag"}],
                             seconds_each=0.1)]},
        {"content": "Looked at both."}])
    b = Brain(core, client, hfov=80, vfov=40)
    b.on_event(lambda k, p: events.append((k, p)))
    core.goto(10, 0).result(2)
    turn = b.ask("look at the black objects one after another").result(10)
    gotos = [c for c in core.cams[0].calls if c[0] == "goto"]
    # both aims computed from the same starting view (pan 10): 10-20 and 10+20
    assert gotos.index(("goto", -10.0, 0.0)) < gotos.index(("goto", 30.0, 0.0))
    assert ("action", "looking at black mug") in events and ("action", "looking at black bag") in events
    assert turn.actions == ["visited 2: black mug, black bag"]
    assert "do not repeat" in client.requests[1][-1]["content"]
    assert len(client.requests) == 2  # no fresh-look round that would invite a second tour
    b.close()


def test_until_stopped_and_spoken_stop(core):  # noqa: F811
    import time
    client = ScriptedClient([{"tool_calls": [call("nod_yes", until_stopped=True)]}, {"content": "x"}])
    b = Brain(core, client)
    fut = b.ask("keep nodding until I say stop")
    time.sleep(1.5)
    assert not fut.done()                                 # still nodding
    n = len(client.requests)
    t = time.monotonic()
    stop = b.ask("OK, stop!")
    assert stop.result(0.1).reply == "Stopped."           # answered without the model
    turn = fut.result(2)
    assert time.monotonic() - t < 1.5 and turn.actions == ["nodded yes until stopped (interrupted)"]
    assert len(client.requests) == n
    b.close()


def test_keep_going_watches_until_finish(core):  # noqa: F811
    notes = []
    client = ScriptedClient([
        {"tool_calls": [call("keep_going", every_seconds=1)]},
        {"content": "Watching the door."},
        {"content": ""},                                   # nothing to report
        {"content": "Someone came in."},
        {"tool_calls": [call("finish")], "content": "Someone came in."}])
    b = Brain(core, client)
    b.on_event(lambda k, p: k == "note" and notes.append(p))
    turn = b.ask("tell me when someone comes in").result(15)
    assert notes == ["Watching the door.", "Someone came in."] and turn.reply == "Someone came in."
    assert "ongoing task" in client.requests[2][-1]["content"]
    b.close()


def test_keep_going_stops_on_interrupt(core):  # noqa: F811
    import time
    client = ScriptedClient([{"tool_calls": [call("keep_going", every_seconds=30)]},
                             {"content": "Watching."}])
    b = Brain(core, client)
    fut = b.ask("watch the room until I say stop")
    time.sleep(0.5)
    b.ask("stop")
    assert fut.result(2).reply == "Stopped."
    b.close()
