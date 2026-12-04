"""Push-to-talk voice input: record from a microphone while a button is held, then transcribe.

    hold ─> Recorder (ffmpeg, ALSA) ─> WAV ─> Gemma (audio in, text out) ─> Brain.ask(text)

The default microphone is the Insta360 Link's own (a USB audio interface next to the camera),
found by USB vendor id. Transcription uses the same local Gemma model as the brain, via Ollama,
so no extra speech model is needed. Nothing leaves the machine.
"""
from __future__ import annotations

import array
import glob
import io
import logging
import math
import os
import shutil
import subprocess
import threading
import time
import wave

log = logging.getLogger("linkbot.voice")

INSTA360_VID = "2e1a"
RATE = 16000                   # what we hand to the model
CAPTURE_RATE = 48000           # what the Link's mic delivers
MIN_SECONDS = 0.3              # shorter presses are treated as accidental
SILENCE_DBFS = -55.0           # peak below this: nobody spoke

TRANSCRIBE_PROMPT = ("Transcribe the speech in this audio exactly, in its original language. "
                     "Output only the spoken words, with no quotes or comments. "
                     "If there is no speech, output nothing.")


class VoiceError(RuntimeError):
    pass


def find_camera_mic() -> str | None:
    """ALSA device of the Insta360 Link's microphone, e.g. 'hw:0', or None if not found."""
    for card in sorted(glob.glob("/sys/class/sound/card[0-9]*")):
        dev = os.path.realpath(os.path.join(card, "device"))
        # the sound card hangs off a USB interface; the vendor id is on its parent device
        for d in (dev, os.path.dirname(dev)):
            try:
                with open(os.path.join(d, "idVendor")) as f:
                    if f.read().strip().lower() == INSTA360_VID:
                        return "hw:" + card.rsplit("card", 1)[1]
            except OSError:
                continue
    return None


def peak_dbfs(pcm: bytes) -> float:
    a = array.array("h", pcm[: len(pcm) // 2 * 2])
    peak = max((abs(x) for x in a), default=0)
    return 20 * math.log10(peak / 32768) if peak else -120.0


def to_wav(pcm: bytes, rate: int = RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


class Recorder:
    """Keeps an ALSA microphone open and hands out takes of 16 kHz mono PCM.

    Between takes only the last PREROLL_S seconds are kept (in memory, then discarded), so a
    take includes the start of a word spoken as the button goes down. Opening the device per
    take would lose ~0.5 s to ffmpeg start-up and pad the end with silence.
    """

    PREROLL_S = 0.5
    TAIL_S = 0.25

    def __init__(self, device: str | None = None, ffmpeg: str | None = None):
        self.device = device or find_camera_mic() or "default"
        self.ffmpeg = ffmpeg or shutil.which("ffmpeg")
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._recording = False
        self.level = -120.0  # recent peak, dBFS, for a meter

    @property
    def available(self) -> bool:
        return bool(self.ffmpeg)

    @property
    def recording(self) -> bool:
        return self._recording

    def open(self) -> None:
        """Start capturing (idempotent; reopens if the device went away)."""
        if self._proc is not None and self._proc.poll() is None:
            return
        if not self.ffmpeg:
            raise VoiceError("ffmpeg not found")
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-f", "alsa", "-channels", "1", "-sample_rate", str(CAPTURE_RATE), "-i", self.device,
               "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._proc = proc
        threading.Thread(target=self._read, args=(proc,), name="linkbot-mic", daemon=True).start()

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _read(self, proc: subprocess.Popen) -> None:
        keep = int(self.PREROLL_S * RATE) * 2
        while True:
            chunk = proc.stdout.read(1600)  # 50 ms
            if not chunk:
                break
            self.level = peak_dbfs(chunk)
            with self._lock:
                self._buf += chunk
                if not self._recording and len(self._buf) > keep:
                    del self._buf[:-keep]

    def start(self) -> None:
        self.open()
        with self._lock:
            self._recording = True

    def stop(self) -> tuple[bytes, float]:
        """End the take. Returns (pcm, seconds). Raises VoiceError if the mic failed."""
        if not self._recording:
            return b"", 0.0
        time.sleep(self.TAIL_S)  # keep the tail of the last word
        with self._lock:
            self._recording = False
            pcm = bytes(self._buf)
            self._buf.clear()
        proc = self._proc
        if not pcm and (proc is None or proc.poll() is not None):
            err = (proc.stderr.read() or b"").decode(errors="replace").strip() if proc else ""
            self._proc = None
            raise VoiceError(f"microphone {self.device} gave no audio" + (f": {err}" if err else ""))
        return pcm, len(pcm) / 2 / RATE

    def cancel(self) -> None:
        try:
            self.stop()
        except VoiceError:
            pass


class Voice:
    """Push-to-talk: press() starts recording; release() transcribes on a thread and calls
    on_text(text), or on_error(message) when nothing usable was heard."""

    def __init__(self, client, recorder: Recorder | None = None):
        self.client = client          # brain.OllamaClient (needs .transcribe(wav) -> str)
        self.recorder = recorder or Recorder()

    def open(self) -> None:
        self.recorder.open()

    def close(self) -> None:
        self.recorder.close()

    def press(self) -> None:
        self.recorder.start()

    def release(self, on_text, on_error) -> threading.Thread:
        def run():
            try:
                pcm, secs = self.recorder.stop()
                if secs < MIN_SECONDS:
                    return on_error("Hold the button while you speak.")
                if peak_dbfs(pcm) < SILENCE_DBFS:
                    return on_error("Didn't hear anything. Check the microphone.")
                t = time.monotonic()
                text = self.client.transcribe(to_wav(pcm)).strip().strip('"“”').strip()
                log.info("transcribed %.1f s of audio in %.1f s", secs, time.monotonic() - t)
                if not text:
                    return on_error("Couldn't make out any words.")
                on_text(text)
            except Exception as e:  # report to the UI rather than dying on a thread
                on_error(str(e))
        th = threading.Thread(target=run, name="linkbot-voice", daemon=True)
        th.start()
        return th
