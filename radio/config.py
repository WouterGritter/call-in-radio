# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later

"""Settings, all from environment variables.

A bad value stops the service at startup with a message naming the variable,
instead of quietly falling back to something else.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Codecs pjsua2 can offer. Anything not listed in CODECS is disabled, so the
# PBX can't pick something lower quality than what the operator asked for.
KNOWN_CODECS = {
    "G722": "G722/16000",
    "PCMU": "PCMU/8000",
    "PCMA": "PCMA/8000",
}


class ConfigError(ValueError):
    pass


def _str(name: str, default: str | None = None) -> str:
    value = os.environ.get(name)
    if value is None or value == "":
        if default is None:
            raise ConfigError(f"{name} is required")
        return default
    return value


def _int(name: str, default: int, low: int | None = None,
         high: int | None = None) -> int:
    raw = os.environ.get(name, "")
    if raw == "":
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            raise ConfigError(f"{name} must be a whole number, got {raw!r}")
    if low is not None and value < low:
        raise ConfigError(f"{name} must be at least {low}, got {value}")
    if high is not None and value > high:
        raise ConfigError(f"{name} must be at most {high}, got {value}")
    return value


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    if raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}")


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw == "":
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _password() -> str:
    """SIP_PASSWORD, or the contents of the file SIP_PASSWORD_FILE names."""
    value = os.environ.get("SIP_PASSWORD", "")
    path = os.environ.get("SIP_PASSWORD_FILE", "")
    if value and path:
        raise ConfigError("set SIP_PASSWORD or SIP_PASSWORD_FILE, not both")
    if path:
        try:
            value = Path(path).read_text().strip()
        except OSError as exc:
            raise ConfigError(f"SIP_PASSWORD_FILE: {exc}")
        if not value:
            raise ConfigError(f"SIP_PASSWORD_FILE {path} is empty")
    return value


@dataclass
class SipConfig:
    # Empty server = don't register anywhere; the service still answers calls
    # sent straight to bind_ip:bind_port (handy for testing).
    server: str = ""
    port: int = 5060
    username: str = "radio"
    password: str = ""
    display_name: str = "Radio"
    bind_ip: str = ""
    bind_port: int = 5060
    rtp_port_low: int = 10000
    rtp_port_high: int = 10099
    codecs: list[str] = field(default_factory=lambda: ["G722", "PCMU", "PCMA"])
    max_calls: int = 16


@dataclass
class RadioConfig:
    stations_dir: Path = Path("/stations")
    state_file: Path = Path("/data/state.json")
    # Clock of the whole audio path. 16 kHz is what G.722 carries; decoding
    # at a higher rate only adds work, since no offered codec goes above it.
    sample_rate: int = 16000
    volume_db: float = 0.0
    tune_ms: int = 450
    remember: bool = True
    # How long a station keeps decoding after its last listener left, so
    # flipping back and forth doesn't restart the decoder every time.
    idle_grace_s: float = 10.0


@dataclass
class Config:
    sip: SipConfig
    radio: RadioConfig
    log_level: str = "INFO"


def load() -> Config:
    codecs = [c.strip().upper() for c in _str("CODECS", "G722,PCMU,PCMA").split(",")
              if c.strip()]
    unknown = [c for c in codecs if c not in KNOWN_CODECS]
    if unknown or not codecs:
        raise ConfigError(f"CODECS: unknown codec(s) {unknown or codecs}; "
                          f"pick from {', '.join(KNOWN_CODECS)}")

    server = os.environ.get("SIP_SERVER", "").strip()
    sip = SipConfig(
        server=server,
        port=_int("SIP_PORT", 5060, 1, 65535),
        username=_str("SIP_USERNAME", "radio"),
        password=_password(),
        display_name=_str("SIP_DISPLAY_NAME", "Radio"),
        bind_ip=os.environ.get("SIP_BIND_IP", "").strip(),
        bind_port=_int("SIP_BIND_PORT", 5060, 1, 65535),
        rtp_port_low=_int("RTP_PORT_LOW", 10000, 1024, 65535),
        rtp_port_high=_int("RTP_PORT_HIGH", 10099, 1024, 65535),
        codecs=codecs,
        max_calls=_int("MAX_CALLS", 16, 1, 32),
    )
    if server and not sip.password:
        raise ConfigError("SIP_PASSWORD is required when SIP_SERVER is set")
    if sip.rtp_port_high <= sip.rtp_port_low:
        raise ConfigError("RTP_PORT_HIGH must be above RTP_PORT_LOW")
    # Every call takes two ports (RTP + RTCP).
    if (sip.rtp_port_high - sip.rtp_port_low + 1) < 2 * sip.max_calls:
        raise ConfigError(
            f"RTP_PORT_LOW..RTP_PORT_HIGH holds {sip.rtp_port_high - sip.rtp_port_low + 1} "
            f"ports, MAX_CALLS={sip.max_calls} needs {2 * sip.max_calls}")

    rate = _int("SAMPLE_RATE", 16000)
    if rate not in (8000, 16000, 32000, 44100, 48000):
        raise ConfigError(f"SAMPLE_RATE must be 8000, 16000, 32000, 44100 or 48000, got {rate}")

    radio = RadioConfig(
        stations_dir=Path(_str("STATIONS_DIR", "/stations")),
        state_file=Path(_str("STATE_FILE", "/data/state.json")),
        sample_rate=rate,
        volume_db=_float("VOLUME_DB", 0.0),
        tune_ms=_int("TUNE_MS", 450, 0, 5000),
        remember=_bool("REMEMBER_STATION", True),
        idle_grace_s=_float("IDLE_GRACE_S", 10.0),
    )
    if not radio.stations_dir.is_dir():
        raise ConfigError(f"STATIONS_DIR {radio.stations_dir} is not a directory")
    level = _str("LOG_LEVEL", "INFO").upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError(f"LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR, got {level}")
    return Config(sip=sip, radio=radio, log_level=level)
