"""The sound of an intercom: less noise, a steadier voice, nothing lost."""
import audioop
import math
import random
import struct

import pytest

from custom_components.tuya_camera.media import enhance

CODECS = list(enhance.ENCODERS)


def scene(level, noise, seconds=6, rumble=0.0):
    """Bursts of a voice-like tone mix over noise, as 16-bit samples. The first second is only noise."""
    rng, samples = random.Random(1), []
    for n in range(8000 * seconds):
        t = n / 8000
        voice = sum(math.sin(2 * math.pi * 150 * k * t + k * k) / k for k in range(2, 16)) * .4
        loud = max(0.0, math.sin(2 * math.pi * 1.5 * t)) if t >= 1 else 0.0
        samples.append(level * voice * loud + rng.gauss(0, noise) + rumble * math.sin(2 * math.pi * 60 * t))
    return struct.pack(f"<{len(samples)}h", *(max(-32768, min(32767, round(x * 32767))) for x in samples))


def run(pcm, codec=CODECS[0], size=160, camera="cam"):
    enhancer = enhance.Enhancer(camera)
    data, size = enhance.ENCODERS[codec](pcm, 2), size * (2 if codec.startswith("L16") else 1)
    out = b"".join(enhancer(data[n:n + size], codec) for n in range(0, len(data), size))
    return enhancer, enhance.DECODERS[codec](out, 2)


def levels(pcm):
    """Decibels while speaking and in the pauses, once settled."""
    talk, pause = [], []
    for n in range(8000 * 3, len(pcm) // 2 - 400, 400):
        wave = math.sin(2 * math.pi * 1.5 * (n + 200) / 8000)
        if abs(wave) > .7:
            (talk if wave > 0 else pause).append(audioop.rms(pcm[2 * n:2 * n + 800], 2) ** 2)
    return [10 * math.log10(max(1, sum(x) / len(x)) / 32768 ** 2) for x in (talk, pause)]


@pytest.fixture(autouse=True)
def speex(request, monkeypatch):
    monkeypatch.setattr(enhance, "_disabled", set())
    if "plain" not in request.node.name:
        pytest.importorskip("pyspeex_noise")


def test_quiet_and_loud_voices_end_up_alike_with_less_noise():
    results = []
    for level, noise in ((.02, .002), (.2, .02)):
        pcm = scene(level, noise, rumble=level)
        _, clear = run(pcm)
        (talk, pause), (talk_out, pause_out) = levels(pcm), levels(clear)
        assert talk_out - pause_out > talk - pause + 8
        results.append(talk_out)
    assert abs(results[0] - results[1]) < 6
    assert min(results) > -30


@pytest.mark.parametrize("codec", CODECS)
@pytest.mark.parametrize("size", [160, 320, 237])
def test_every_format_and_packet_size_keeps_its_length(codec, size):
    pcm = scene(.1, .01, 2)
    enhancer, clear = run(pcm, codec, size)
    assert 0 <= len(pcm) - len(clear) <= 2 * 82  # At most one block waits for the next packet.
    assert enhancer.stats["state"] == "on" and enhancer.stats["peak_in"] < 0
    assert levels_close(clear, run(pcm, CODECS[2], size)[1])


def levels_close(one, other):
    return abs(audioop.rms(one, 2) - audioop.rms(other, 2)) < 250


def test_silence_stays_silent():
    assert audioop.max(run(bytes(32000))[1], 2) < 100


def test_switching_it_off_passes_the_sound_untouched_at_once():
    enhancer, sound = enhance.Enhancer("cam"), audioop.lin2ulaw(scene(.1, .01, 1), 2)[:160]
    assert enhancer(sound, CODECS[0]) != sound
    enhance.set_enhanced("cam", False)
    assert enhancer(sound, CODECS[0]) == sound and enhancer.stats["state"] == "off"
    enhance.set_enhanced("cam", True)
    assert enhancer(sound, CODECS[0]) != sound


def test_plain_sound_when_the_filter_is_missing_or_breaks(monkeypatch):
    monkeypatch.setattr(enhance, "AudioProcessor", None)
    assert enhance.Enhancer("cam")(b"abc", CODECS[0]) == b"abc"

    class Broken:
        def __init__(self, *_): ...
        def Process10ms(self, _): raise ValueError

    monkeypatch.setattr(enhance, "AudioProcessor", Broken)
    enhancer = enhance.Enhancer("cam")
    assert enhancer(bytes(160), CODECS[0]) == enhancer(bytes(160), CODECS[0]) == bytes(160)
    assert enhancer.stats["state"] == "failed: ValueError"
