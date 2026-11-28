# call-in-radio

Dial a phone number, get a radio station. Built as a **GTA VI radio simulator**
for desk phones on a home PBX: call the radio extension and you're dropped into
a station that's "live", mid-song, exactly where it would be if it had been
broadcasting all along.

> Unofficial fan project, not affiliated with Rockstar Games or Grand Theft
> Auto. Independently written: it contains no code, audio or other assets from
> any game. See [Disclaimer](#disclaimer).

- **Live, not on demand.** Each station is a looping audio file with a fixed
  place in its loop for every moment in time. Hang up and call back ten seconds
  later and you've missed ten seconds of radio.
- **Synced across phones.** Everyone on the same station hears the same audio
  at the same moment, whichever phone, whichever codec.
- **Flip stations with the keypad.** `#` next, `*` previous, or type a station
  number. A short burst of static plays while the dial moves.
- **Remembers your station.** Each caller (by caller ID) gets back the station
  they last listened to. A first-time caller lands on a random one.
- **Costs nothing when nobody listens.** No station decodes, no stream runs.

Technically it's a general "looping live radio over SIP" service: any folder
of audio files works. The GTA VI stations are just what it was built for.

## Getting the GTA VI stations

This repo ships no audio. Full rips of the in-game stations are on YouTube at
[@gta6-radiostation](https://www.youtube.com/@gta6-radiostation); what you do
with that is up to you. Any format ffmpeg reads works (mp3, flac, ogg, opus,
m4a, wav...).

## How it works

```
position = (unix_time / 20 ms + offset) mod frames_in_file
offset   = crc32(station_id) mod frames_in_file
```

The station id is the file name without its extension, so each station gets
its own fixed offset (stations don't all start their loop at the same moment),
and the same offset after every restart. Nothing needs to run for this to
hold.

While at least one caller is tuned in, one `ffmpeg` decodes that station from
the live moment into a few seconds of shared buffer, at the rate of the audio
path (16 kHz mono by default, which is what G.722 carries). Every listener
reads the same frames from it; PJSIP then resamples and encodes per call (G.722
for wideband phones, G.711 for the rest). So a station is decoded once however
many people listen, and only the cheap last step (encoding) happens per call,
which it has to anyway: every RTP stream has its own encoder state. When the
last listener leaves, the station keeps decoding for `IDLE_GRACE_S` (so
flipping back and forth doesn't restart ffmpeg every time) and then stops.

Each caller follows the PBX's media clock and re-anchors to the wall clock if
it ever drifts more than 60 ms, so long calls stay in sync.

Stations are ordered by file name. To pick the dial order, prefix the files
(`01 - ...`, `02 - ...`); renaming a file changes its id, so its offset moves
and remembered choices for it are forgotten. A prefix shared by every file
(like `GTA 6 - `) is dropped from the names in the log.

## Keys

| Key | Does |
|-----|------|
| `#` | next station |
| `*` | previous station |
| digits | jump to that station number; applied once you've typed as many digits as the highest number has (`07` or `7` + a 1.5 s pause with 25 stations) |

Keys must reach the service as RFC 2833 telephone-events (the default almost
everywhere; on Asterisk/FreePBX set the extension's DTMF mode to RFC 2833 or
auto).

## Running it

1. Create an extension on your PBX for the radio (a plain SIP extension with a
   password). Allow G.722 first, then G.711 (ulaw/alaw), and RFC 2833 DTMF. No
   voicemail, no call waiting needed; it takes up to `MAX_CALLS` calls at once.
2. `cp .env.example .env` and fill in the PBX address, extension and password.
   Set `SIP_BIND_IP` to this host's address as the PBX sees it, and pick
   `SIP_BIND_PORT` and the RTP range so they don't collide with other SIP
   software on the host.
3. `cp compose.example.yaml compose.yaml`, point the stations volume at your
   audio folder, then `docker compose up -d --build`.
4. Watch `docker compose logs -f` for `registered (200 OK)` and `ready`, then
   dial the extension.

It runs with host networking: RTP needs a whole port range and the SDP must
carry the host's real address, and Docker's port NAT gets in the way of both.

All settings are environment variables, documented in `.env.example`. A bad
value stops the service at startup with a message naming the variable.

## Testing without a PBX

Leave `SIP_SERVER` empty and the service answers calls sent straight to its
address. `tools/testcall.py` is a small test caller that records what it hears
and can press keys:

```sh
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
SIP_BIND_IP=127.0.0.1 SIP_BIND_PORT=5070 STATIONS_DIR=~/stations \
  STATE_FILE=/tmp/radio/state.json .venv/bin/python -m radio
# in another shell: listen 12 s, press # at 4 s, type 07 at 8 s
.venv/bin/python tools/testcall.py sip:radio@127.0.0.1:5070 -s 12 -k 4:# -k 8:07 -o call.wav
```

Unit tests (need ffmpeg on the PATH): `.venv/bin/python -m pytest -q tests`.

## License

Copyright 2026 Wouter Gritter. Licensed under the GNU General Public License
v3.0 or later (`GPL-3.0-or-later`); see [LICENSE](LICENSE). Each file carries
an [SPDX](https://spdx.dev/learn/handling-license-info/) header saying so.

## Disclaimer

This is an unofficial fan project. It is not affiliated with, endorsed by,
sponsored by or connected to Rockstar Games, Take-Two Interactive, or the
Grand Theft Auto franchise in any way. "Grand Theft Auto", "GTA" and the names
of the in-game radio stations are trademarks of their respective owners and
are mentioned here only to describe the use case this was built for.

call-in-radio itself is a generic, independently written program that plays
audio files you supply. It contains and distributes no code, audio, music or
other assets from any game. Linking to a third-party YouTube channel is not
an endorsement of that channel, and you alone are responsible for making sure
you have the right to use, and to play over your phone system, whatever audio
you feed it.

## Limits

- G.722 (7 kHz audio) is the best a desk phone gets here; the prebuilt
  `pjsua2-python` wheel has no Opus. A PJSIP build with Opus and a PBX that
  passes it through would give full-band audio, at `SAMPLE_RATE=48000`.
- Python 3.12: that's what the `pjsua2-python` wheel is built for.
