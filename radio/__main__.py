# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later

"""Entry point: python -m radio"""
from __future__ import annotations

import logging
import random
import signal
import sys
import threading

from . import config as config_mod
from .sip import RadioPhone
from .stations import Dial
from .tuner import Memory, Tuner, make_static, tune_frames

_LOGGER = logging.getLogger("radio")


def main() -> int:
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(level=cfg.log_level,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    radio = cfg.radio
    dial = Dial.scan(radio.stations_dir, radio.sample_rate, radio.volume_db,
                     radio.idle_grace_s,
                     cache=radio.state_file.with_name("durations.json"))
    total_h = sum(s.duration_s for s in dial.stations) / 3600
    _LOGGER.info("%d stations, %.1f hours of radio:", len(dial), total_h)
    for station in dial.stations:
        _LOGGER.info("  %2d  %s (%.0f min)", station.index + 1, station.name,
                     station.duration_s / 60)

    memory = Memory(radio.state_file) if radio.remember else None
    static = make_static(radio.sample_rate)
    frames = tune_frames(radio.tune_ms)
    rng = random.Random()

    def make_tuner(caller: str) -> Tuner:
        return Tuner(dial, caller, memory, static, frames, rng)

    phone = RadioPhone(cfg.sip, radio.sample_rate, make_tuner)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        phone.start()
        _LOGGER.info("ready")
        while not stop.wait(1.0):
            phone.reap()
    finally:
        _LOGGER.info("shutting down")
        phone.stop()
        dial.stop()
        if memory is not None:
            memory.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
