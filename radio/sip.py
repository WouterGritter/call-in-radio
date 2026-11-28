# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later

"""SIP side: register one extension, answer every call, feed it a Tuner.

Threading rules (PJSIP's, easy to get wrong):
* callbacks run on PJSIP's threads; any of *our* threads that calls into
  pjsua2 must be registered first (`_register_thread`).
* media ports and calls are destroyed on the main thread, never inside their
  own callbacks, and always before the endpoint goes away.
"""
from __future__ import annotations

import gc
import logging
import re
import threading
import time
from typing import Callable, Optional

import pjsua2 as pj

from .config import KNOWN_CODECS, SipConfig
from .tuner import Tuner

_LOGGER = logging.getLogger(__name__)

_USER_RE = re.compile(r"sips?:([^@;>]+)@")


def caller_id(remote_uri: str) -> str:
    """'"Living room" <sip:101@pbx>' -> '101'."""
    match = _USER_RE.search(remote_uri)
    return match.group(1) if match else remote_uri.strip()


class _Port(pj.AudioMediaPort):
    def __init__(self, tuner: Tuner) -> None:
        super().__init__()
        self.tuner = tuner

    def onFrameRequested(self, frame) -> None:
        try:
            data = self.tuner.next_frame()
        except Exception:
            _LOGGER.exception("tuner failed")
            data = self.tuner.dial[0].silence
        frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
        frame.buf = pj.ByteVector(data)

    def onFrameReceived(self, frame) -> None:
        pass


class _Call(pj.Call):
    def __init__(self, phone: "RadioPhone", account: pj.Account, call_id: int) -> None:
        super().__init__(account, call_id)
        self.phone = phone
        self.call_id = call_id
        self.caller = ""
        self.tuner: Optional[Tuner] = None
        self.port: Optional[_Port] = None
        self.audio: Optional[pj.AudioMedia] = None
        self.started = time.monotonic()

    def onCallState(self, prm) -> None:
        try:
            info = self.getInfo()
        except pj.Error:
            return
        if info.state == pj.PJSIP_INV_STATE_DISCONNECTED:
            minutes = (time.monotonic() - self.started) / 60
            _LOGGER.info("%s hung up after %.1f min", self.caller, minutes)
            self.phone._finished(self)

    def onCallMediaState(self, prm) -> None:
        info = self.getInfo()
        for index, media in enumerate(info.media):
            if (media.type == pj.PJMEDIA_TYPE_AUDIO
                    and media.status == pj.PJSUA_CALL_MEDIA_ACTIVE):
                self._wire(self.getAudioMedia(index))
                return
        self._unwire()          # on hold, or between renegotiations

    def onDtmfDigit(self, prm) -> None:
        if self.tuner is not None:
            _LOGGER.debug("%s pressed %s", self.caller, prm.digit)
            self.tuner.press(prm.digit)

    def _wire(self, audio: pj.AudioMedia) -> None:
        # A re-INVITE brings a new media session: rewire to it, keep the tuner.
        self._unwire()
        if self.tuner is None:
            self.tuner = self.phone.make_tuner(self.caller)
        if self.port is None:
            fmt = pj.MediaFormatAudio()
            fmt.type = pj.PJMEDIA_TYPE_AUDIO
            fmt.clockRate = self.phone.sample_rate
            fmt.channelCount = 1
            fmt.bitsPerSample = 16
            fmt.frameTimeUsec = 20_000
            self.port = _Port(self.tuner)
            self.port.createPort(f"radio-{self.call_id}", fmt)
        self.port.startTransmit(audio)
        self.audio = audio

    def _unwire(self) -> None:
        audio, self.audio = self.audio, None
        if audio is not None and self.port is not None:
            try:
                self.port.stopTransmit(audio)
            except pj.Error:
                pass


class _Account(pj.Account):
    def __init__(self, phone: "RadioPhone") -> None:
        super().__init__()
        self.phone = phone
        self.registered = threading.Event()

    def onRegState(self, prm) -> None:
        info = self.getInfo()
        if info.regIsActive and prm.code // 100 == 2:
            if not self.registered.is_set():
                _LOGGER.info("registered (%s %s)", prm.code, prm.reason)
            self.registered.set()
        else:
            self.registered.clear()
            _LOGGER.warning("registration: %s %s", prm.code, prm.reason)

    def onIncomingCall(self, prm) -> None:
        self.phone._incoming(self, prm.callId)


class RadioPhone:
    def __init__(self, cfg: SipConfig, sample_rate: int,
                 make_tuner: Callable[[str], Tuner]) -> None:
        self.cfg = cfg
        self.sample_rate = sample_rate
        self.make_tuner = make_tuner
        self._endpoint: Optional[pj.Endpoint] = None
        self._account: Optional[_Account] = None
        self._calls: dict[int, _Call] = {}
        self._done: list[_Call] = []
        self._lock = threading.Lock()

    @property
    def calls(self) -> int:
        with self._lock:
            return len(self._calls)

    def start(self, register_timeout: float = 20.0) -> None:
        ep = pj.Endpoint()
        ep.libCreate()
        config = pj.EpConfig()
        config.logConfig.level = 1
        config.logConfig.consoleLevel = 1
        config.uaConfig.userAgent = "call-in-radio"
        config.uaConfig.maxCalls = self.cfg.max_calls
        config.medConfig.clockRate = self.sample_rate
        config.medConfig.sndClockRate = self.sample_rate
        config.medConfig.channelCount = 1
        config.medConfig.audioFramePtime = 20
        config.medConfig.quality = 10           # best resampler
        config.medConfig.ecTailLen = 0          # nothing to cancel: we never listen
        # Silence suppression would cut the RTP stream in quiet passages.
        config.medConfig.noVad = True
        ep.libInit(config)

        transport = pj.TransportConfig()
        transport.port = self.cfg.bind_port
        if self.cfg.bind_ip:
            transport.boundAddress = self.cfg.bind_ip
        ep.transportCreate(pj.PJSIP_TRANSPORT_UDP, transport)
        ep.audDevManager().setNullDev()
        ep.libStart()
        self._endpoint = ep

        wanted = [KNOWN_CODECS[c] for c in self.cfg.codecs]
        for info in ep.codecEnum2():
            match = next((i for i, w in enumerate(wanted)
                          if info.codecId.startswith(w)), None)
            ep.codecSetPriority(info.codecId, 0 if match is None else 255 - match)
        _LOGGER.info("pjsip %s on %s:%d, RTP %d-%d, codecs %s, audio at %d Hz",
                     ep.libVersion().full, self.cfg.bind_ip or "0.0.0.0",
                     self.cfg.bind_port, self.cfg.rtp_port_low,
                     self.cfg.rtp_port_high, ", ".join(self.cfg.codecs),
                     self.sample_rate)

        acc = _Account(self)
        acc.create(self._account_config())
        self._account = acc
        if self.cfg.server:
            _LOGGER.info("registering %s@%s:%d", self.cfg.username,
                         self.cfg.server, self.cfg.port)
            if not acc.registered.wait(register_timeout):
                raise RuntimeError(
                    f"could not register {self.cfg.username} at "
                    f"{self.cfg.server}:{self.cfg.port} within {register_timeout:.0f}s")
        else:
            _LOGGER.info("SIP_SERVER is empty: not registering; answering calls "
                         "sent straight to this address")

    def _account_config(self) -> pj.AccountConfig:
        cfg = self.cfg
        acc = pj.AccountConfig()
        host = cfg.server or cfg.bind_ip or "127.0.0.1"
        port = cfg.port if cfg.server else cfg.bind_port
        acc.idUri = f'"{cfg.display_name}" <sip:{cfg.username}@{host}:{port}>'
        if cfg.server:
            acc.regConfig.registrarUri = f"sip:{cfg.server}:{cfg.port}"
            acc.regConfig.timeoutSec = 300
            acc.regConfig.retryIntervalSec = 30
            cred = pj.AuthCredInfo("digest", "*", cfg.username, 0, cfg.password)
            acc.sipConfig.authCreds.append(cred)
        media = acc.mediaConfig.transportConfig
        media.port = cfg.rtp_port_low
        media.portRange = cfg.rtp_port_high - cfg.rtp_port_low
        if cfg.bind_ip:
            media.boundAddress = cfg.bind_ip
        return acc

    def _incoming(self, account: pj.Account, call_id: int) -> None:
        call = _Call(self, account, call_id)
        try:
            call.caller = caller_id(call.getInfo().remoteUri)
        except pj.Error:
            call.caller = "unknown"
        with self._lock:
            self._calls[call_id] = call
        _LOGGER.info("call from %s (%d listening)", call.caller, len(self._calls))
        param = pj.CallOpParam()
        param.statusCode = 200
        try:
            call.answer(param)
        except pj.Error as exc:
            _LOGGER.warning("answering %s failed: %s", call.caller, exc.info())

    def _finished(self, call: _Call) -> None:
        call._unwire()
        if call.tuner is not None:
            call.tuner.close()
        with self._lock:
            self._calls.pop(call.call_id, None)
            self._done.append(call)

    def reap(self) -> None:
        """Destroy finished calls. Main thread only."""
        with self._lock:
            done, self._done = self._done, []
        for call in done:
            call.port = None
            del call
        if done:
            gc.collect()

    def stop(self) -> None:
        ep = self._endpoint
        if ep is None:
            return
        try:
            ep.hangupAllCalls()
        except pj.Error:
            pass
        deadline = time.monotonic() + 3
        while self.calls and time.monotonic() < deadline:
            time.sleep(0.1)
        with self._lock:
            leftover = list(self._calls.values())
            self._calls.clear()
        for call in leftover:
            self._finished(call)
        self.reap()
        if self._account is not None:
            try:
                self._account.shutdown()
            except pj.Error:
                pass
            self._account = None
        gc.collect()
        ep.libDestroy()
        self._endpoint = None
