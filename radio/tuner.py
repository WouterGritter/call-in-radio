# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later

"""One caller's radio: which station, the tuning static, the keypad.

Pure Python and clock-driven by `next_frame()`, which the SIP layer calls once
per 20 ms frame from the media thread. Keys arrive on another thread and are
queued, so all station switching happens on the media clock.

Keys:  #  next station      *  previous station
       digits: jump straight to that station number (1-based)
"""
from __future__ import annotations

import array
import json
import logging
import math
import queue
import random
import threading
from pathlib import Path
from typing import Optional

from .stations import FRAMES_PER_SECOND, Dial, Station

_LOGGER = logging.getLogger(__name__)

# A typed number is applied after this long without another digit, or as
# soon as it has as many digits as the highest station number.
DIGIT_TIMEOUT_FRAMES = int(1.5 * FRAMES_PER_SECOND)
# Re-anchor to the wall clock when a caller drifts more than this.
RESYNC_EVERY_FRAMES = FRAMES_PER_SECOND
RESYNC_SLACK_FRAMES = 3
# Static keeps going until the station's decoder delivers (a fresh station
# takes up to a couple of seconds to seek); past this something is broken,
# and the caller hears silence instead of endless static.
MAX_STATIC_FRAMES = 10 * FRAMES_PER_SECOND
FADE_FRAMES = 3


def make_static(sample_rate: int, seconds: float = 2.0, seed: int = 2077) -> list[bytes]:
    """Frames of between-stations hiss with a little crackle, ~-20 dBFS."""
    rng = random.Random(seed)
    frame_samples = sample_rate * 20 // 1000
    count = int(seconds * 1000) // 20
    frames = []
    low = 0.0
    for _ in range(count):
        samples = array.array("h")
        for _ in range(frame_samples):
            white = rng.uniform(-1.0, 1.0)
            low += 0.35 * (white - low)          # take the edge off the hiss
            value = 0.55 * low + 0.12 * white
            if rng.random() < 0.002:             # crackle
                value += rng.choice((-1, 1)) * rng.uniform(0.3, 0.6)
            samples.append(int(max(-1.0, min(1.0, value * 0.3)) * 32767))
        frames.append(samples.tobytes())
    return frames


def _fade(frame: bytes, gain: float) -> bytes:
    samples = array.array("h", frame)
    for i, v in enumerate(samples):
        samples[i] = int(v * gain)
    return samples.tobytes()


# Caller IDs that don't identify anyone: never remembered.
ANONYMOUS = {"", "unknown", "anonymous", "restricted", "private", "s"}


class Memory:
    """caller -> last station id, saved to a JSON file in the background."""

    def __init__(self, path: Optional[Path]) -> None:
        self.path = path
        self._data: dict[str, str] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._dirty = threading.Event()
        if path is not None and path.exists():
            try:
                loaded = json.loads(path.read_text())
                self._data = {str(k): str(v) for k, v in loaded.get("callers", {}).items()}
            except (OSError, ValueError, AttributeError) as exc:
                raise RuntimeError(f"can't read {path}: {exc}") from exc
        if path is not None:
            threading.Thread(target=self._saver, name="memory", daemon=True).start()

    def get(self, caller: str) -> Optional[str]:
        if caller.lower() in ANONYMOUS:
            return None
        with self._lock:
            return self._data.get(caller)

    def set(self, caller: str, sid: str) -> None:
        if caller.lower() in ANONYMOUS or self.path is None:
            return
        with self._lock:
            if self._data.get(caller) == sid:
                return
            self._data[caller] = sid
        self._dirty.set()

    def flush(self) -> None:
        if self.path is None:
            return
        with self._write_lock:
            with self._lock:
                text = json.dumps({"callers": self._data}, indent=1, sort_keys=True)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(text)
            tmp.replace(self.path)

    def _saver(self) -> None:
        while True:
            self._dirty.wait()
            self._dirty.clear()
            try:
                self.flush()
            except OSError:
                _LOGGER.exception("saving %s failed", self.path)


class Tuner:
    def __init__(self, dial: Dial, caller: str, memory: Optional[Memory],
                 static: list[bytes], tune_frames: int,
                 rng: Optional[random.Random] = None) -> None:
        self.dial = dial
        self.caller = caller
        self.memory = memory
        self._static = static
        self._tune_frames = tune_frames
        self._keys: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._digits = ""
        self._digit_age = 0
        self._static_pos = 0
        self._tuning = 0            # frames of static left
        self._static_frames = 0     # static played since the last tune
        self._cursor = 0            # absolute frame number we play next
        self._since_sync = 0
        self.station: Optional[Station] = None
        self.misses = 0             # frames the decoder didn't have in time
        self.closed = False

        start = None
        if memory is not None:
            sid = memory.get(caller)
            start = dial.by_id(sid) if sid else None
        if start is None:
            start = dial[(rng or random).randrange(len(dial))]
        self._tune(start, remember=False)

    # -- keypad (any thread) ----------------------------------------------
    def press(self, key: str) -> None:
        self._keys.put(key)

    # -- media clock --------------------------------------------------------
    def next_frame(self) -> bytes:
        if self.closed:
            return self.dial[0].silence
        self._handle_keys()
        station = self.station
        assert station is not None
        self._since_sync += 1
        if self._since_sync >= RESYNC_EVERY_FRAMES:
            self._since_sync = 0
            live = station.live_frame()
            if abs(self._cursor - live) > RESYNC_SLACK_FRAMES:
                _LOGGER.debug("%s: resync %+d frames", self.caller, live - self._cursor)
                self._cursor = live

        frame = station.read(self._cursor)
        self._cursor += 1
        if self._tuning > 0:
            # Static while the dial moves; the station is already "playing"
            # underneath, so the static costs those frames of the broadcast.
            # It holds until the station has audio, so a slow decoder start
            # sounds like a longer tune instead of a gap of silence.
            self._static_frames += 1
            if frame is None and self._tuning <= FADE_FRAMES:
                if self._static_frames > MAX_STATIC_FRAMES:
                    _LOGGER.warning("%s: %s gave no audio within %d s",
                                    self.caller, station.name,
                                    MAX_STATIC_FRAMES // FRAMES_PER_SECOND)
                    self._tuning = 0
                    self.misses += 1
                    return station.silence
                return self._noise()
            self._tuning -= 1
            if self._tuning < FADE_FRAMES and frame is not None:
                return _fade(frame, 1.0 - self._tuning / FADE_FRAMES)
            return self._noise()
        if frame is None:
            self.misses += 1
            return station.silence
        return frame

    def _noise(self) -> bytes:
        noise = self._static[self._static_pos % len(self._static)]
        self._static_pos += 1
        return noise

    def _handle_keys(self) -> None:
        if self._digits:
            self._digit_age += 1
            if self._digit_age >= DIGIT_TIMEOUT_FRAMES:
                self._apply_digits()
        while True:
            try:
                key = self._keys.get_nowait()
            except queue.Empty:
                return
            if key == "#":
                self._digits = ""
                self._tune(self.dial[self.station.index + 1])
            elif key == "*":
                self._digits = ""
                self._tune(self.dial[self.station.index - 1])
            elif key.isdigit():
                self._digits += key
                self._digit_age = 0
                if len(self._digits) >= len(str(len(self.dial))):
                    self._apply_digits()

    def _apply_digits(self) -> None:
        digits, self._digits = self._digits, ""
        number = int(digits)
        if 1 <= number <= len(self.dial):
            self._tune(self.dial[number - 1])
        else:
            _LOGGER.info("%s: no station %s (1-%d)", self.caller, digits, len(self.dial))

    def _tune(self, station: Station, remember: bool = True) -> None:
        old = self.station
        if old is station:
            return
        station.join()
        if old is not None:
            old.leave()
        self.station = station
        self._cursor = station.live_frame()
        self._since_sync = 0
        # Even with TUNE_MS=0 a fresh station gets static until it has audio.
        self._tuning = max(self._tune_frames, 1)
        self._static_frames = 0
        _LOGGER.info("%s: tuned to %d/%d %s (at %s)", self.caller or "caller",
                     station.index + 1, len(self.dial), station.name,
                     _clock(station.position_s(self._cursor)))
        if remember and self.memory is not None:
            self.memory.set(self.caller, station.id)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.station is not None:
            if self.memory is not None:
                self.memory.set(self.caller, self.station.id)
            self.station.leave()


def _clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def tune_frames(tune_ms: int) -> int:
    return math.ceil(tune_ms / 20)
