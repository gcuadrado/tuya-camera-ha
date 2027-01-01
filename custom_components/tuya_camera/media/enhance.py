"""Make the people in front of an intercom easier to understand.

Three steps, all on short blocks so that the sound is hardly delayed: cut the
rumble below the voice, as telephones do; lower the steady noise; and bring quiet
and loud voices to the same level. The last two are Speex, which Home Assistant
already carries for its voice assistants.
"""
from __future__ import annotations

import audioop
import logging
import math
import struct
from array import array

try:
    from pyspeex_noise import AudioProcessor
except ImportError:  # The sound then passes unchanged.
    AudioProcessor = None

_LOGGER = logging.getLogger(__name__)
RATE = 8000
CUTOFF = 250  # Hz. Engines and wind are mostly below it, and speech is mostly above.
STAGES = (0.5412, 1.3066)  # Together, a fourth-order Butterworth filter.
NOISE = -30  # Decibels, at most.
LEVEL = 10000.0  # Speex loudness target for the voice.
BLOCK = 320  # Bytes: 10 ms at the 16 kHz that Speex is built for.
FULL_SCALE = 32768
DECODERS = {"PCMU/8000/1": audioop.ulaw2lin, "PCMA/8000/1": audioop.alaw2lin, "L16/8000/1": audioop.byteswap}
ENCODERS = {"PCMU/8000/1": audioop.lin2ulaw, "PCMA/8000/1": audioop.lin2alaw, "L16/8000/1": audioop.byteswap}

_disabled: set[str] = set()


def set_enhanced(camera_id: str, enabled: bool) -> None:
    """Applies at once, also in the middle of a call."""
    (_disabled.discard if enabled else _disabled.add)(camera_id)


class HighPass:
    """Cut the low rumble, continuing smoothly from one packet to the next."""

    def __init__(self) -> None:
        self.stages = []
        angle = 2 * math.pi * CUTOFF / RATE
        for quality in STAGES:
            alpha, cos = math.sin(angle) / (2 * quality), math.cos(angle)
            b = (1 + cos) / 2 / (1 + alpha)
            self.stages.append([b, -2 * cos / (1 + alpha), (1 - alpha) / (1 + alpha), 0.0, 0.0])

    def __call__(self, pcm: bytes) -> bytes:
        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        for stage in self.stages:
            b, a1, a2, z1, z2 = stage
            out = array("d", bytes(8 * len(samples)))
            for n, x in enumerate(samples):
                y = b * x + z1
                z1 = z2 - 2 * b * x - a1 * y
                z2 = b * x - a2 * y
                out[n] = y
            stage[3:] = z1, z2
            samples = out
        return struct.pack(f"<{len(samples)}h", *(max(-32768, min(32767, round(x))) for x in samples))


class Enhancer:
    """Take packets of one session and return them clearer, in the same format."""

    def __init__(self, camera_id: str) -> None:
        self.camera_id = camera_id
        self.stats = {"state": "off", "peak_in": None, "peak_out": None}
        self.processor = None
        self.failed = AudioProcessor is None
        if self.failed:
            self.stats["state"] = "unavailable"

    def _start(self) -> None:
        self.high_pass, self.processor = HighPass(), AudioProcessor(LEVEL, NOISE)
        self.up = self.down = None
        self.pending = b""
        self.stats["state"] = "on"

    def __call__(self, data: bytes, codec: str) -> bytes:
        """May return less than it was given; the rest comes with the next packet."""
        if self.failed:
            return data
        if self.camera_id in _disabled:
            self.processor, self.stats["state"] = None, "off"
            return data
        try:
            if self.processor is None:
                self._start()
            pcm = DECODERS[codec](data, 2)
            self._note_peak("peak_in", pcm)
            wide, self.up = audioop.ratecv(self.high_pass(pcm), 2, 1, RATE, 2 * RATE, self.up)
            self.pending += wide
            whole = len(self.pending) - len(self.pending) % BLOCK
            wide = b"".join(self.processor.Process10ms(self.pending[n:n + BLOCK]).audio
                            for n in range(0, whole, BLOCK))
            self.pending = self.pending[whole:]
            pcm, self.down = audioop.ratecv(wide, 2, 1, 2 * RATE, RATE, self.down)
            self._note_peak("peak_out", pcm)
            return ENCODERS[codec](pcm, 2)
        except Exception as err:  # noqa: BLE001 - Plain sound is always better than none.
            self.failed, self.stats["state"] = True, f"failed: {type(err).__name__}"
            _LOGGER.warning("Voice enhancement stopped: %s", type(err).__name__)
            return data

    def _note_peak(self, name: str, pcm: bytes) -> None:
        if peak := audioop.max(pcm, 2):
            level = round(20 * math.log10(peak / FULL_SCALE), 1)
            if self.stats[name] is None or level > self.stats[name]:
                self.stats[name] = level
