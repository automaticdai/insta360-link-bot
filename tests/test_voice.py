import array
import math
import threading
import wave
import io

from linkbot.voice import RATE, Voice, peak_dbfs, to_wav


def tone(seconds, amp=8000):
    return array.array("h", (int(amp * math.sin(2 * math.pi * 440 * i / RATE))
                             for i in range(int(seconds * RATE)))).tobytes()


class FakeRecorder:
    def __init__(self, pcm):
        self.pcm, self.recording, self.opened = pcm, False, False
        self.level = -120.0

    def open(self): self.opened = True
    def close(self): self.opened = False
    def start(self): self.recording = True

    def stop(self):
        self.recording = False
        return self.pcm, len(self.pcm) / 2 / RATE


class FakeSTT:
    def __init__(self, text="look at the door"):
        self.text, self.wavs = text, []

    def transcribe(self, wav):
        self.wavs.append(wav)
        return self.text


def run_take(voice):
    got, done = {}, threading.Event()
    voice.press()
    voice.release(lambda t: (got.update(text=t), done.set()),
                  lambda m: (got.update(error=m), done.set()))
    assert done.wait(3)
    return got


def test_take_is_transcribed_as_wav():
    stt = FakeSTT('"Look at the door."')
    got = run_take(Voice(stt, FakeRecorder(tone(1.0))))
    assert got == {"text": "Look at the door."}           # quotes stripped
    with wave.open(io.BytesIO(stt.wavs[0])) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (RATE, 1, 2)
        assert abs(w.getnframes() - RATE) < 10


def test_short_silent_and_empty_takes_are_reported():
    assert "Hold" in run_take(Voice(FakeSTT(), FakeRecorder(tone(0.1))))["error"]
    assert "Didn't hear" in run_take(Voice(FakeSTT(), FakeRecorder(bytes(RATE * 2))))["error"]
    assert "words" in run_take(Voice(FakeSTT("  "), FakeRecorder(tone(1.0))))["error"]


def test_transcription_errors_are_reported():
    class Broken(FakeSTT):
        def transcribe(self, wav): raise RuntimeError("ollama down")
    assert run_take(Voice(Broken(), FakeRecorder(tone(1.0)))) == {"error": "ollama down"}


def test_levels():
    assert peak_dbfs(bytes(100)) == -120.0
    assert -13 < peak_dbfs(tone(0.1, 8000)) < -11
    assert to_wav(b"\0\0" * 10)[:4] == b"RIFF"
