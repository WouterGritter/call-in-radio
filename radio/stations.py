# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later

"""Stations: looping audio files that behave like live broadcasts.

Every station has a fixed place in its loop for every moment in time:

    frame = (unix_time / 20 ms + offset) mod frames_in_file

where `offset` comes from a hash of the station's id. Nothing has to run for
that to hold, so a station that nobody listens to costs nothing, and anyone
tuning in lands on the same spot as everyone else. Hang up and call back ten
seconds later and you've missed ten seconds, like a real radio.

While at least one caller listens, one ffmpeg process decodes the station
just ahead of that moment into a short shared buffer, and every listener reads
the same frames from it, whatever codec their call uses.
"""
from __future__ import annotations

import collections
import json
import os
import logging
import re
import subprocess
import threading
import time
import zlib
from pathlib import Path
from typing import Callable, Optional

_LOGGER = logging.getLogger(__name__)

FRAME_MS = 20
FRAMES_PER_SECOND = 1000 // FRAME_MS

AUDIO_SUFFIXES = {".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".wav", ".wma"}

# How far the decoder runs ahead of the live moment, and how much it keeps
# behind it for listeners whose clock lags a little.
AHEAD_FRAMES = 3 * FRAMES_PER_SECOND
BEHIND_FRAMES = 2 * FRAMES_PER_SECOND
# A decoder further than this from where listeners are seeks instead.
# Behind is allowed much more: a seek deep into a long mp3 takes ffmpeg up to
# a couple of seconds before the first frame, and after that it decodes at
# ~100x real time, so it catches up on its own in a few milliseconds.
# Re-seeking instead would start the same slow seek over, forever.
SEEK_SLACK_AHEAD_FRAMES = FRAMES_PER_SECOND
SEEK_SLACK_BEHIND_FRAMES = 30 * FRAMES_PER_SECOND


def station_name(stem: str) -> str:
    """A display name from a file name: drop trailing [ids] and (notes)."""
    name = re.sub(r"\s*\[[^\]]*\]\s*$", "", stem)
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name)
    return name.strip() or stem


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        raise RuntimeError(f"ffprobe gave no duration for {path.name}: {out!r}")


class Station:
    def __init__(self, index: int, sid: str, path: Path, duration_s: float,
                 sample_rate: int, volume_db: float = 0.0,
                 idle_grace_s: float = 10.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.index = index          # 0-based position in the dial
        self.id = sid               # stable key: memory + offset hash
        self.name = station_name(sid)
        self.path = path
        self.sample_rate = sample_rate
        self.frame_samples = sample_rate * FRAME_MS // 1000
        self.frame_bytes = self.frame_samples * 2
        self.frames = int(duration_s * FRAMES_PER_SECOND)
        if self.frames < FRAMES_PER_SECOND:
            raise RuntimeError(f"{path.name} is shorter than a second")
        self.offset = zlib.crc32(sid.encode("utf-8")) % self.frames
        self.volume_db = volume_db
        self.idle_grace_s = idle_grace_s
        self._clock = clock
        self.silence = bytes(self.frame_bytes)

        self._lock = threading.Lock()
        self._buf: collections.deque[bytes] = collections.deque()
        self._base = 0              # absolute frame number of _buf[0]
        self._listeners = 0
        self._last_left = 0.0
        self._thread: Optional[threading.Thread] = None
        self.decoder_starts = 0     # decoder threads started (tests, logs)

    @property
    def duration_s(self) -> float:
        return self.frames / FRAMES_PER_SECOND

    # -- the live moment ---------------------------------------------------
    def live_frame(self, now: Optional[float] = None) -> int:
        """Absolute frame number on air right now. Position = this % frames."""
        if now is None:
            now = self._clock()
        return int(now * FRAMES_PER_SECOND) + self.offset

    def position_s(self, frame: int) -> float:
        return (frame % self.frames) / FRAMES_PER_SECOND

    # -- listeners ---------------------------------------------------------
    @property
    def listeners(self) -> int:
        return self._listeners

    @property
    def decoding(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def join(self) -> None:
        with self._lock:
            self._listeners += 1
            if not self.decoding:
                self._buf.clear()
                self._base = self.live_frame()
                self.decoder_starts += 1
                self._thread = threading.Thread(
                    target=self._run, name=f"decode-{self.index + 1}", daemon=True)
                self._thread.start()

    def leave(self) -> None:
        with self._lock:
            self._listeners = max(0, self._listeners - 1)
            if self._listeners == 0:
                self._last_left = time.monotonic()

    def read(self, frame: int) -> Optional[bytes]:
        """Frame `frame` (absolute), or None if it isn't decoded (yet)."""
        with self._lock:
            idx = frame - self._base
            if 0 <= idx < len(self._buf):
                return self._buf[idx]
        return None

    def stop(self) -> None:
        """Stop decoding now, listeners or not (shutdown)."""
        with self._lock:
            self._listeners = 0
            self._last_left = 0.0
            self.idle_grace_s = 0.0
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)

    # -- decoder -----------------------------------------------------------
    def _spawn(self, frame: int) -> subprocess.Popen:
        start = (frame % self.frames) / FRAMES_PER_SECOND
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
        if start > 0:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", str(self.path), "-vn", "-ac", "1",
                "-ar", str(self.sample_rate)]
        if self.volume_db:
            cmd += ["-af", f"volume={self.volume_db}dB"]
        cmd += ["-f", "s16le", "-"]
        _LOGGER.debug("%s: decoding from %.1fs", self.name, start)
        return subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, bufsize=0)

    @staticmethod
    def _kill(proc: Optional[subprocess.Popen]) -> None:
        if proc is not None:
            proc.kill()
            proc.wait()

    def _run(self) -> None:
        _LOGGER.info("%s: on air (decoder started at %.1fs of %.0fs)",
                     self.name, self.position_s(self.live_frame()), self.duration_s)
        # Local on purpose: a new decoder thread may start while this one
        # winds down, and each must only ever kill its own ffmpeg.
        proc: Optional[subprocess.Popen] = None
        stream = None
        next_frame = 0      # absolute frame number the decoder produces next
        try:
            while True:
                with self._lock:
                    if (self._listeners == 0
                            and time.monotonic() - self._last_left >= self.idle_grace_s):
                        self._buf.clear()
                        self._thread = None
                        break
                    live = self.live_frame()
                    # Drop what nobody needs any more.
                    while self._buf and self._base < live - BEHIND_FRAMES:
                        self._buf.popleft()
                        self._base += 1
                    in_step = (proc is not None
                               and live - SEEK_SLACK_BEHIND_FRAMES <= next_frame
                               <= live + AHEAD_FRAMES + SEEK_SLACK_AHEAD_FRAMES)
                    if not in_step:
                        # First start, or the clock jumped: start over at now.
                        self._buf.clear()
                        self._base = live
                        next_frame = live
                    ahead = next_frame - live
                if not in_step:
                    self._kill(proc)
                    proc = self._spawn(next_frame)
                    stream = _Reader(proc.stdout)
                if ahead >= AHEAD_FRAMES:
                    time.sleep(0.05)
                    continue

                # The loop point: whatever ffmpeg has left is cut, and a file
                # that ends early is padded, so the loop is exactly `frames`.
                if next_frame % self.frames == 0 and in_step:
                    self._kill(proc)
                    proc = self._spawn(next_frame)
                    stream = _Reader(proc.stdout)
                data = stream.read(self.frame_bytes) if stream is not None else b""
                if len(data) < self.frame_bytes:
                    data = data + bytes(self.frame_bytes - len(data))
                with self._lock:
                    if next_frame == self._base + len(self._buf):
                        self._buf.append(data)
                next_frame += 1
        except Exception:
            _LOGGER.exception("%s: decoder crashed", self.name)
            with self._lock:
                self._buf.clear()
                self._thread = None
        finally:
            self._kill(proc)
            _LOGGER.info("%s: off air", self.name)


class _Reader:
    """Reads exact sizes from a pipe; after EOF it only returns b''."""

    def __init__(self, pipe) -> None:
        self._pipe = pipe
        self._eof = False

    def read(self, size: int) -> bytes:
        if self._eof:
            return b""
        chunks = []
        while size > 0:
            chunk = self._pipe.read(size)
            if not chunk:
                self._eof = True
                break
            chunks.append(chunk)
            size -= len(chunk)
        return b"".join(chunks)


class Dial:
    """All stations, in dial order (sorted by file name)."""

    def __init__(self, stations: list[Station]) -> None:
        if not stations:
            raise RuntimeError("no stations")
        self.stations = stations
        self._by_id = {s.id: s for s in stations}

    def __len__(self) -> int:
        return len(self.stations)

    def __getitem__(self, index: int) -> Station:
        return self.stations[index % len(self.stations)]

    def by_id(self, sid: str) -> Optional[Station]:
        return self._by_id.get(sid)

    def stop(self) -> None:
        for station in self.stations:
            station.stop()

    @classmethod
    def scan(cls, folder: Path, sample_rate: int, volume_db: float = 0.0,
             idle_grace_s: float = 10.0, cache: Optional[Path] = None) -> "Dial":
        files = sorted((p for p in folder.iterdir()
                        if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES),
                       key=lambda p: p.name.casefold())
        if not files:
            raise RuntimeError(f"no audio files in {folder} "
                               f"({', '.join(sorted(AUDIO_SUFFIXES))})")
        durations = _DurationCache(cache)
        stations = [Station(i, p.stem, p, durations.get(p), sample_rate,
                            volume_db, idle_grace_s)
                    for i, p in enumerate(files)]
        durations.save()
        _strip_common_prefix(stations)
        return cls(stations)


def _strip_common_prefix(stations: list[Station]) -> None:
    """'GTA 6 - Flash FM', 'GTA 6 - V-Rock' -> 'Flash FM', 'V-Rock'."""
    if len(stations) < 2:
        return
    prefix = os.path.commonprefix([s.name for s in stations])
    # Only cut at a separator, never mid-word.
    cut = max(prefix.rfind(sep) + len(sep) for sep in (" - ", " _ ", ": ", " | "))
    if cut > 2 and all(len(s.name) > cut for s in stations):
        for s in stations:
            s.name = s.name[cut:].strip()


class _DurationCache:
    """ffprobe results keyed by name+size+mtime, so restarts are instant."""

    def __init__(self, path: Optional[Path]) -> None:
        self.path = path
        self.data: dict[str, float] = {}
        self.dirty = False
        if path is not None and path.exists():
            try:
                self.data = json.loads(path.read_text())
            except (OSError, ValueError):
                _LOGGER.warning("ignoring unreadable %s", path)

    def get(self, file: Path) -> float:
        st = file.stat()
        key = f"{file.name}|{st.st_size}|{int(st.st_mtime)}"
        if key not in self.data:
            self.data[key] = probe_duration(file)
            self.dirty = True
        return self.data[key]

    def save(self) -> None:
        if self.path is None or not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        tmp.replace(self.path)
