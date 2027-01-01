"""Talk to a video intercom over its running LAN session.

Protocol from thekoma/aventproxy pkg/lan/talk.go by Luuk Visser (MIT): command 8
opens and closes the speaker on the control conversation; audio frames go out on
P2P channel 2, in the format the device reports for its own microphone.
"""
from __future__ import annotations

import asyncio
import audioop
import logging
import math
import struct
import time
from contextlib import suppress
from functools import lru_cache

from .crypto import seal
from .pace import TALK_SECONDS, mark_call

_LOGGER = logging.getLogger(__name__)
MAGIC = 0x12345678
CMD_AUDIO_INFO, CMD_SPEAKER, CMD_VERSION = 2, 8, 10
CODEC_PCM, CODEC_G711U = 0x81, 0x85
SAMPLE_RATES = {0: 8000, 3: 16000}
CHUNK = 320
QUEUE_CHUNKS = 12  # Half a second of 8 kHz mu-law; drop rather than add delay.
REPLY_TIMEOUT = 8
IDLE_TIMEOUT = 2.0
RETRY_PAUSE = 10.0
DEFAULT_GAIN, MAX_GAIN = 12.0, 24.0  # Decibels.
FULL_SCALE = 32124  # The loudest mu-law sample.
KNEE = 0.6  # Above this share of full scale the voice is rounded off, never cut.

_gains: dict[str, float] = {}


def set_gain(camera_id: str, decibels: float) -> None:
    """Applies at once, also in the middle of a talk."""
    _gains[camera_id] = min(MAX_GAIN, max(0.0, decibels))


@lru_cache(maxsize=32)
def gain_table(decibels: float) -> bytes:
    """Map each mu-law byte to its louder one: no state, no delay and hardly any work."""
    if not decibels:
        return bytes(range(256))
    factor, louder = 10 ** (decibels / 20), []
    for sample in struct.unpack("<256h", audioop.ulaw2lin(bytes(range(256)), 2)):
        level = abs(sample) / FULL_SCALE * factor
        if level > KNEE:
            level = KNEE + (1 - KNEE) * math.tanh((level - KNEE) / (1 - KNEE))
        louder.append(round(math.copysign(level * FULL_SCALE, sample)))
    return audioop.lin2ulaw(struct.pack("<256h", *louder), 2)


def command(request: int, cmd: int, payload: bytes) -> bytes:
    return struct.pack("<IIIHHI", MAGIC, request, 0, cmd, 0, len(payload)) + payload


def speaker(request: int, *, stop: bool) -> bytes:
    return command(request, CMD_SPEAKER, struct.pack("<II", 0, int(stop)))


def frame(request: int, audio: tuple[int, int, int, int], clock: int, data: bytes) -> bytes:
    return struct.pack("<8I", MAGIC, request, *audio, clock & 0xFFFFFFFF, len(data)) + data


def outcome(version: tuple[int, int], result: int) -> bool | None:
    """True when the device agreed, None to keep waiting, False when it refused."""
    if version < (1, 1):
        return result == 1
    if version == (1, 1):
        return {1: None, 3: True}.get(result, False)
    return result in (1, 4)


SILENCE = b"\xff" * 160


class Talker:
    """One speaker lease per session: opened by the first audio, closed when it stops."""

    def __init__(self, session) -> None:
        self.session = session
        self.audio: tuple[int, int, int, int] | None = None
        self.version = (0, 0)
        self.media_conv: int | None = None
        self.stats = {"state": "idle", "sent": 0, "dropped": 0, "result": None,
                      "gain": None, "peak_in": None, "peak_out": None}
        self._request = 6
        self._replies: asyncio.Queue = asyncio.Queue(4)
        self._chunks: asyncio.Queue = asyncio.Queue(QUEUE_CHUNKS)
        self._pending = b""
        self._rate_state = None
        self._last_audio = 0.0
        self._retry_at = 0.0
        self._task: asyncio.Task | None = None
        self._opened = False
        self.answered = False  # The speaker opened in this session; intercoms then film in color.

    @property
    def supported(self) -> bool:
        if self.audio is None or self.version[0] >= 2:
            return False
        _, rate, bits, channels = self.audio
        return channels == 0 and (SAMPLE_RATES.get(rate) == 8000 or (SAMPLE_RATES.get(rate) == 16000 and bits == 1))

    def control(self, plain: bytes) -> None:
        """Read the device's audio format, protocol version and speaker answers."""
        if len(plain) < 20:
            return
        _, request, kind, cmd, _, size = struct.unpack_from("<IIIHHI", plain)
        payload = plain[20:20 + size]
        if kind != 1 or len(payload) < size:
            return
        if cmd == CMD_AUDIO_INFO and size >= 24:
            self.audio = struct.unpack_from("<4I", payload, 8)
        elif cmd == CMD_VERSION and size >= 4:
            word = struct.unpack_from("<I", payload)[0]
            self.version = (word >> 16, word & 0xFFFF)
        elif cmd == CMD_SPEAKER and size >= 8 and not self._replies.full():
            self._replies.put_nowait((request, struct.unpack_from("<I", payload, 4)[0]))

    async def answer(self) -> bool:
        """Open the speaker for a moment without a sound. Intercoms leave night vision then."""
        until = time.monotonic() + REPLY_TIMEOUT + .5
        while not self.answered and time.monotonic() < until and not self.session.failed.is_set():
            self.write(SILENCE, call=False)
            await asyncio.sleep(.02)
        return self.answered

    def write(self, ulaw: bytes, *, call: bool = True) -> None:
        """Take 8 kHz mono mu-law. Never blocks; late audio is dropped."""
        now = time.monotonic()
        if not self.supported or self.media_conv is None or self.session.failed.is_set() or now < self._retry_at:
            return
        self._last_audio = now
        if call:
            mark_call(self.session.camera["camera_id"], TALK_SECONDS)
        if self._task is None or self._task.done():
            self._pending, self._rate_state = b"", None
            while not self._chunks.empty():
                self._chunks.get_nowait()
            self._task = asyncio.create_task(self._run())
        gain = _gains.get(self.session.camera["camera_id"], DEFAULT_GAIN)
        louder = ulaw.translate(gain_table(gain))
        self.stats["gain"] = gain
        self._note_peak("peak_in", ulaw)
        self._note_peak("peak_out", louder)
        self._pending += self._encode(louder)
        while len(self._pending) >= CHUNK:
            chunk, self._pending = self._pending[:CHUNK], self._pending[CHUNK:]
            if self._chunks.full():
                self._chunks.get_nowait()
                self.stats["dropped"] += 1
            self._chunks.put_nowait(chunk)

    def _note_peak(self, name: str, ulaw: bytes) -> None:
        """Loudest moment of the session in dBFS, to tell a quiet phone from a quiet speaker."""
        if peak := audioop.max(audioop.ulaw2lin(ulaw, 2), 2):
            level = round(20 * math.log10(peak / FULL_SCALE), 1)
            if self.stats[name] is None or level > self.stats[name]:
                self.stats[name] = level

    def _encode(self, ulaw: bytes) -> bytes:
        if SAMPLE_RATES[self.audio[1]] == 8000:
            return ulaw
        pcm = audioop.ulaw2lin(ulaw, 2)
        pcm, self._rate_state = audioop.ratecv(pcm, 2, 1, 8000, 16000, self._rate_state)
        return pcm

    def _send_control(self, message: bytes) -> None:
        self.session._channel(0).send(seal(self.session.aes_key, message))

    async def _open(self, request: int) -> bool:
        while not self._replies.empty():
            self._replies.get_nowait()
        self._opened = True  # From here on, every way out must send the stop.
        self._send_control(speaker(request, stop=False))
        try:
            async with asyncio.timeout(REPLY_TIMEOUT):
                while True:
                    answered, result = await self._replies.get()
                    if answered != request:
                        continue
                    self.stats["result"] = result
                    if (agreed := outcome(self.version, result)) is not None:
                        return agreed
        except TimeoutError:
            self.stats["result"] = "no_answer"
            return False

    async def _run(self) -> None:
        self._request = 7 if self._request >= 0xFFFF else self._request + 1
        request = self._request
        try:
            self.stats["state"] = "opening"
            if not await self._open(request):
                self.stats["state"] = "refused"
                self._retry_at = time.monotonic() + RETRY_PAUSE
                _LOGGER.warning("The device did not open its speaker (answer %s)", self.stats["result"])
                return
            self.stats["state"], self.answered = "talking", True
            rate = SAMPLE_RATES[self.audio[1]]
            codec = CODEC_G711U if rate == 8000 else CODEC_PCM
            audio = (codec, *self.audio[1:])
            every = CHUNK / (rate if codec == CODEC_G711U else rate * 2)
            channel = self.session._channel((self.media_conv & ~0xFFFF) | 2)
            following = 0.0
            while time.monotonic() - self._last_audio < IDLE_TIMEOUT:
                try:
                    chunk = await asyncio.wait_for(self._chunks.get(), .5)
                except TimeoutError:
                    continue
                now = time.monotonic()
                following = max(following, now)
                await asyncio.sleep(following - now)
                channel.send(seal(self.session.aes_key, frame(request, audio, int(time.time() * 1000), chunk)))
                self.stats["sent"] += 1
                following += every
            self.stats["state"] = "idle"
        except (BufferError, OSError) as err:  # A failed talk must not end the video.
            self.stats["state"] = "failed"
            self._retry_at = time.monotonic() + RETRY_PAUSE
            _LOGGER.warning("Talking to the device failed: %s", type(err).__name__)
        finally:
            self.close_speaker()

    def close_speaker(self) -> None:
        if self._opened:
            self._opened = False
            with suppress(OSError, BufferError):
                self._send_control(speaker(0, stop=True))

    async def close(self) -> None:
        """Close the speaker while the transport is still up."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            await asyncio.sleep(.05)  # The KCP tick flushes the stop.
