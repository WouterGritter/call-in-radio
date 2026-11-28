#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Test caller: dial the radio, press keys, record what comes back.

    python tools/testcall.py sip:radio@127.0.0.1:5070 -s 10 -k 4:# -k 7:05 -o call.wav

Calls the address directly (no PBX needed when the radio runs with an empty
SIP_SERVER). `-k SECONDS:KEYS` sends DTMF at that moment of the call.
`--codec` pins one codec, to hear what a narrowband phone gets.
"""
from __future__ import annotations

import argparse
import sys
import threading
import time

import pjsua2 as pj


class Call(pj.Call):
    def __init__(self, acc):
        super().__init__(acc)
        self.media = threading.Event()
        self.ended = threading.Event()
        self.audio = None

    def onCallState(self, prm):
        info = self.getInfo()
        if info.state == pj.PJSIP_INV_STATE_DISCONNECTED:
            print(f"disconnected: {info.lastStatusCode} {info.lastReason}")
            self.ended.set()

    def onCallMediaState(self, prm):
        info = self.getInfo()
        for i, m in enumerate(info.media):
            if m.type == pj.PJMEDIA_TYPE_AUDIO and m.status == pj.PJSUA_CALL_MEDIA_ACTIVE:
                self.audio = self.getAudioMedia(i)
                self.media.set()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("uri")
    ap.add_argument("-s", "--seconds", type=float, default=8)
    ap.add_argument("-k", "--keys", action="append", default=[],
                    help="SECONDS:DIGITS, e.g. 3:# or 5:12")
    ap.add_argument("-o", "--output", default="call.wav")
    ap.add_argument("--codec", default="", help="G722, PCMU or PCMA")
    ap.add_argument("--port", type=int, default=5099, help="local SIP port")
    ap.add_argument("--rtp", type=int, default=12000, help="local RTP port")
    ap.add_argument("--user", default="test", help="caller id to present")
    args = ap.parse_args()
    keys = sorted((float(k.split(":", 1)[0]), k.split(":", 1)[1]) for k in args.keys)

    ep = pj.Endpoint()
    ep.libCreate()
    cfg = pj.EpConfig()
    cfg.logConfig.level = 1
    cfg.logConfig.consoleLevel = 1
    cfg.medConfig.clockRate = 16000
    cfg.medConfig.sndClockRate = 16000
    cfg.medConfig.noVad = True
    ep.libInit(cfg)
    tc = pj.TransportConfig()
    tc.port = args.port
    ep.transportCreate(pj.PJSIP_TRANSPORT_UDP, tc)
    ep.audDevManager().setNullDev()
    ep.libStart()
    if args.codec:
        want = {"G722": "G722/16000", "PCMU": "PCMU/8000", "PCMA": "PCMA/8000"}[args.codec.upper()]
        for c in ep.codecEnum2():
            ep.codecSetPriority(c.codecId, 255 if c.codecId.startswith(want) else 0)

    acc_cfg = pj.AccountConfig()
    acc_cfg.idUri = f"sip:{args.user}@127.0.0.1:{args.port}"
    acc_cfg.mediaConfig.transportConfig.port = args.rtp
    acc = pj.Account()
    acc.create(acc_cfg)

    call = Call(acc)
    call.makeCall(args.uri, pj.CallOpParam(True))
    if not call.media.wait(10):
        print("no media", file=sys.stderr)
        return 1
    print("codec:", call.getStreamInfo(0).codecName, call.getStreamInfo(0).codecClockRate)
    rec = pj.AudioMediaRecorder()
    rec.createRecorder(args.output)
    call.audio.startTransmit(rec)
    t0 = time.monotonic()
    while time.monotonic() - t0 < args.seconds and not call.ended.is_set():
        if keys and time.monotonic() - t0 >= keys[0][0]:
            _, digits = keys.pop(0)
            print(f"{time.monotonic() - t0:5.2f}s press {digits}")
            call.dialDtmf(digits)
        time.sleep(0.02)
    print(f"recorded {time.monotonic() - t0:.1f}s at t={time.time():.3f}")
    call.audio.stopTransmit(rec)
    del rec
    if not call.ended.is_set():
        call.hangup(pj.CallOpParam())
        call.ended.wait(3)
    del call
    acc.shutdown()
    ep.libDestroy()
    return 0


if __name__ == "__main__":
    sys.exit(main())
