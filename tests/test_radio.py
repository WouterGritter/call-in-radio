# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later

import array
import time
import wave
from pathlib import Path

import pytest

from radio.stations import FRAMES_PER_SECOND, Dial, Station, station_name
from radio.tuner import Memory, Tuner, make_static

RATE = 16000
FRAME_SAMPLES = RATE // FRAMES_PER_SECOND
SECONDS = 10


def value_of(frame_in_file: int) -> int:
    return (frame_in_file + 1) * 8


@pytest.fixture(scope="session")
def marked_wav(tmp_path_factory) -> Path:
    """10 s where every 20 ms frame is a constant equal to value_of(frame)."""
    path = tmp_path_factory.mktemp("audio") / "marked.wav"
    samples = array.array("h")
    for frame in range(SECONDS * FRAMES_PER_SECOND):
        samples.extend([value_of(frame)] * FRAME_SAMPLES)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())
    return path


def frame_value(data: bytes) -> int:
    samples = array.array("h", data)
    assert len(set(samples)) == 1, "frame mixes two source frames"
    return samples[0]


def wait_for(station: Station, frame: int, timeout: float = 5.0) -> bytes:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = station.read(frame)
        if data is not None:
            return data
        time.sleep(0.01)
    raise AssertionError(f"frame {frame} never decoded")


def make_station(path: Path, sid: str = "test", index: int = 0, clock=time.time,
                 grace: float = 0.2) -> Station:
    return Station(index, sid, path, SECONDS, RATE, idle_grace_s=grace, clock=clock)


def test_station_name():
    assert station_name("GTA 6 - Flash FM _ Full Radio Station (80 Songs) [Y_ELedvsw7U]") \
        == "GTA 6 - Flash FM _ Full Radio Station"
    assert station_name("Plain") == "Plain"


def test_live_frame_is_clock_plus_stable_offset(marked_wav):
    a = make_station(marked_wav, "alpha", clock=lambda: 1000.0)
    b = make_station(marked_wav, "alpha", clock=lambda: 1000.0)
    c = make_station(marked_wav, "bravo", clock=lambda: 1000.0)
    assert a.offset == b.offset            # same id -> same offset, every restart
    assert a.offset != c.offset
    assert a.live_frame(1001.0) - a.live_frame(1000.0) == FRAMES_PER_SECOND


def test_decodes_the_frame_on_air(marked_wav):
    station = make_station(marked_wav)
    station.join()
    try:
        live = station.live_frame() + 5
        assert frame_value(wait_for(station, live)) == value_of(live % station.frames)
        # and the following ones, in order
        for f in range(live + 1, live + 20):
            assert frame_value(wait_for(station, f)) == value_of(f % station.frames)
    finally:
        station.stop()


def test_loops_exactly_at_the_end(marked_wav):
    probe = make_station(marked_wav)
    frames = probe.frames
    # Put "now" 0.3 s before the loop point.
    shift = (frames - 15 - probe.live_frame(time.time()) % frames) / FRAMES_PER_SECOND
    clock = lambda: time.time() + shift
    station = make_station(marked_wav, clock=clock)
    station.join()
    try:
        live = station.live_frame()
        start = live
        seen = [frame_value(wait_for(station, f)) for f in range(start, start + 40)]
        expected = [value_of(f % frames) for f in range(start, start + 40)]
        assert seen == expected
        assert value_of(0) in seen and value_of(frames - 1) in seen
    finally:
        station.stop()


def test_listeners_share_one_decoder_and_it_stops_when_idle(marked_wav):
    station = make_station(marked_wav, grace=0.2)
    dial = Dial([station])
    static = make_static(RATE, 0.2)
    one = Tuner(dial, "101", None, static, 0)
    two = Tuner(dial, "102", None, static, 0)
    try:
        time.sleep(0.3)
        assert station.listeners == 2 and station.decoder_starts == 1
        a = [one.next_frame() for _ in range(10)]
        b = [two.next_frame() for _ in range(10)]
        assert a == b and one.misses == 0
    finally:
        one.close()
        two.close()
    assert station.listeners == 0
    time.sleep(0.6)
    assert not station.decoding


def test_keys_switch_stations(marked_wav):
    stations = [make_station(marked_wav, f"s{i:02d}", i) for i in range(12)]
    dial = Dial(stations)
    tuner = Tuner(dial, "101", None, make_static(RATE, 0.2), 2)
    try:
        tuner._tune(stations[0])
        for key, want in (("#", 1), ("#", 2), ("*", 1), ("*", 0), ("*", 11)):
            tuner.press(key)
            tuner.next_frame()
            assert tuner.station.index == want
        # Two digits with 12 stations: applied as soon as both are in.
        tuner.press("0"); tuner.press("4")
        tuner.next_frame()
        assert tuner.station.index == 3
        tuner.press("1"); tuner.press("2")
        tuner.next_frame()
        assert tuner.station.index == 11
        # One digit waits for the timeout, then applies.
        tuner.press("7")
        tuner.next_frame()
        assert tuner.station.index == 11
        for _ in range(80):
            tuner.next_frame()
        assert tuner.station.index == 6
        # Out of range: ignored.
        tuner.press("9"); tuner.press("9")
        tuner.next_frame()
        assert tuner.station.index == 6
        # Only one station decodes at a time.
        assert sum(s.listeners for s in stations) == 1
    finally:
        tuner.close()
        for s in stations:
            s.stop()


def test_tuning_static_then_station(marked_wav):
    station = make_station(marked_wav)
    static = make_static(RATE, 0.2)
    tuner = Tuner(Dial([station]), "101", None, static, 10)
    try:
        time.sleep(0.3)
        first = [tuner.next_frame() for _ in range(7)]
        assert first == static[:7]
        rest = [tuner.next_frame() for _ in range(10)][3:]
        for data in rest:
            frame_value(data)          # a clean station frame
    finally:
        tuner.close()
        station.stop()


def test_memory_remembers_per_caller(marked_wav, tmp_path):
    stations = [make_station(marked_wav, f"s{i}", i) for i in range(3)]
    dial = Dial(stations)
    path = tmp_path / "state.json"
    memory = Memory(path)
    tuner = Tuner(dial, "101", memory, [], 0)
    tuner._tune(stations[2])
    tuner.close()
    memory.flush()
    again = Tuner(dial, "101", Memory(path), [], 0)
    assert again.station is stations[2]
    again.close()
    for s in stations:
        s.stop()


def test_anonymous_callers_are_not_remembered(marked_wav, tmp_path):
    station = make_station(marked_wav, "s0")
    memory = Memory(tmp_path / "state.json")
    for who in ("Unknown", "anonymous", ""):
        memory.set(who, station.id)
        assert memory.get(who) is None
    station.stop()


class SlowStation(Station):
    """ffmpeg that takes a while to produce its first frame, like a deep
    seek into a long mp3 (0.5-1.5 s measured)."""

    def __init__(self, *args, delay: float = 1.5, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.delay = delay
        self.spawns = 0

    def _spawn(self, frame):
        # Only seeks are slow; restarting at the loop point (0 s) is instant,
        # and the short test file may loop during the test.
        if frame % self.frames:
            self.spawns += 1
            time.sleep(self.delay)
        return super()._spawn(frame)


def test_static_covers_a_slow_decoder_start(marked_wav):
    """Regression: a fresh station played static, then silence, then music."""
    station = SlowStation(0, "slow", marked_wav, SECONDS, RATE, idle_grace_s=0.2)
    static = make_static(RATE, 0.5)
    tuner = Tuner(Dial([station]), "101", None, static, 5)
    out = []
    try:
        t0 = time.monotonic()
        for i in range(150):                      # 3 s, paced like the media clock
            out.append(tuner.next_frame())
            time.sleep(max(0.0, t0 + (i + 1) * 0.02 - time.monotonic()))
    finally:
        tuner.close()
        station.stop()
    assert station.silence not in out, "silence gap between static and station"
    first = next(i for i, f in enumerate(out) if len(set(array.array("h", f))) == 1)
    # Station audio started, and every frame after the fade-in is the station.
    assert first < 120
    for data in out[first + 3:]:
        frame_value(data)
    assert station.spawns == 1, "the decoder re-seeked while starting up"
