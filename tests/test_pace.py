"""The rhythm measured on the real intercom: 25 pictures/s, stuck behind a full one every 0.5 s."""
import asyncio
import itertools
import statistics
import time

import pytest

from custom_components.tuya_camera.media import lan, pace
from custom_components.tuya_camera.media.pace import Smoother
from custom_components.tuya_camera.media.rtsp import MediaSource


async def play(smoother, seconds, period=0.04, stall=0.2, every=0.5, pieces=6, cuts=(), cut=0.9):
    """Full pictures arrive in pieces during the stall and hold back the next ones."""
    start, free, sent = time.monotonic(), 0.0, []
    count = int(seconds / period)
    group = round(every / period)
    for n in range(count):
        full = n % group == 0
        begin = max(n * period, free)
        if n in cuts:
            begin += cut
        free = begin + (stall if full else 0.004)
        for piece in range(pieces if full else 1):
            at = begin + (free - begin) * piece / pieces
            await asyncio.sleep(max(0, start + at - time.monotonic()))
            smoother("video", bytes([piece]), 0, piece == (pieces if full else 1) - 1)
            sent.append(n)
    return sent


@pytest.mark.parametrize("period", [0.04, 1 / 15])
def test_even_rhythm(period):
    async def run():
        out = []
        smoother = Smoother(lambda *a: out.append((time.monotonic(), *a)))
        sent = await play(smoother, 7, period)
        await asyncio.sleep(1.2)
        assert len(out) == len(sent)  # Nothing is lost, and order is kept.
        assert [o[4] for o in out].count(True) == int(7 / period)
        ends = [o for o in out if o[4]]
        settled = [o for o in ends if o[0] - out[0][0] > 3]
        gaps = [b[0] - a[0] for a, b in itertools.pairwise(settled)]
        stamps = [(b[3] - a[3]) / 90000 for a, b in itertools.pairwise(settled)]
        print(f"\nperiod {period:.3f}: output max {max(gaps):.3f}s, sd {statistics.pstdev(gaps):.4f}; "
              f"stamps {min(stamps):.3f}-{max(stamps):.3f}; {smoother.stats}")
        assert max(gaps) < period + 0.05
        assert period - 0.012 < min(stamps) and max(stamps) < period + 0.012
        assert smoother.stats["resyncs"] == 0
    asyncio.run(run())


def test_real_interruption_restarts_the_clock_and_close_stops():
    async def run():
        out = []
        smoother = Smoother(lambda *a: out.append((time.monotonic(), *a)), delay=0.05)
        smoother("video", b"a", 0, True)
        await asyncio.sleep(3.2)
        smoother("video", b"b", 0, True)
        smoother("audio", b"s", 7, False)
        await asyncio.sleep(0.12)
        assert [(o[1], o[2]) for o in out] == [("video", b"a"), ("video", b"b"), ("audio", b"s")]
        assert out[1][3] > out[0][3] and out[2][3] == 7 and smoother.stats["resyncs"] == 1
        smoother("video", b"c", 0, True)
        smoother.close()
        await asyncio.sleep(0.1)
        assert len(out) == 3 and not smoother.timers
    asyncio.run(run())


def test_pictures_arriving_during_goodbye_do_not_look_like_a_new_stream():
    """The camera keeps sending until it gets the disconnect message."""
    async def run():
        states = []

        class Session:
            def __init__(self, packet):
                self.failed, self.smoother = asyncio.Event(), Smoother(packet, delay=0.05)

            async def close(self):
                self.smoother.close()
                self.smoother("video", b"\x61late", 0, True)
                await asyncio.sleep(0)

        async def factory(packet):
            session = Session(packet)
            session.smoother("video", b"\x61first", 0, True)
            return session

        source = MediaSource(factory, lambda: states.append("video"), lambda _: states.append("standby"))
        queue = await source.acquire()
        await asyncio.sleep(0.1)
        await source.release(queue)
        await asyncio.sleep(0.15)
        assert states == ["video", "standby"]
        assert not source.video_seen
    asyncio.run(run())


def test_only_intercoms_are_smoothed():
    async def run():
        local = {"host": "127.0.0.1", "local_key": "0123456789abcdef"}

        def packet(*_): ...
        assert lan.LanSession({"local": local}, "u", packet).packet is packet
        door = {**local, "schema": [{"id": 1, "code": "accessory_lock", "property": {"type": "bool"}}]}
        assert isinstance(lan.LanSession({"local": door}, "u", packet).packet, Smoother)
    asyncio.run(run())


def test_long_cuts_are_hidden_after_the_first():
    async def run():
        out = []
        smoother = Smoother(lambda *a: out.append((time.monotonic(), *a)))
        start = time.monotonic()
        sent = await play(smoother, 14, cuts=(75, 175, 275), cut=0.8)
        await asyncio.sleep(1.9)
        assert len(out) == len(sent)
        ends = [o for o in out if o[4]]
        gaps = [(b[0] - a[0], a[0] - start) for a, b in itertools.pairwise(ends)]
        first = max(g for g, at in gaps if at < 5.5)
        later = max(g for g, at in gaps if at > 5.5)
        print(f"\n0.8 s cuts: worst gap {first:.2f}s at the first, {later:.3f}s after; {smoother.stats}")
        assert later < 0.2 and smoother.delay <= 1.5
    asyncio.run(run())


def test_delay_shrinks_when_the_wifi_recovers(monkeypatch):
    monkeypatch.setattr(pace, "HOLD", 1.0)
    monkeypatch.setattr(pace, "SHRINK", 0.5)

    async def run():
        smoother = Smoother(lambda *_: None)
        smoother.delay = 0.9
        await play(smoother, 4, stall=0.01)
        assert smoother.delay == smoother.least
    asyncio.run(run())


def test_call_mode_sends_sound_at_once_and_holds_the_picture_briefly():
    async def run():
        out, live = [], [False]
        smoother = Smoother(lambda *a: out.append((time.monotonic(), *a)), live=lambda: live[0])
        loop = asyncio.get_running_loop()
        loop.call_later(2, live.__setitem__, 0, True)
        loop.call_later(6, live.__setitem__, 0, False)
        real, came = smoother.__call__, {"video": [], "audio": []}

        def feed(kind, *a):
            came[kind].append(time.monotonic())
            real(kind, *a)

        async def sound():
            for n in range(225):
                feed("audio", b"s", n, False)
                await asyncio.sleep(0.04)
        speaking = asyncio.create_task(sound())
        await play(feed, 9)
        await speaking
        await asyncio.sleep(1.2)
        start = came["video"][0]
        video, audio = ([o for o in out if o[1] == kind] for kind in ("video", "audio"))
        assert len(video) == len(came["video"]) and len(audio) == len(came["audio"])
        def lag(got, sent, a, b):
            return [o[0] - c for o, c in zip(got, sent, strict=True) if a < c - start < b]
        sound_lag = max(lag(audio, came["audio"], 2.3, 5.8))
        picture_lag = statistics.median(lag(video, came["video"], 3, 5.8))
        camera_lag = statistics.median(lag(video, came["video"], 7.5, 9))
        gaps = [b[0] - a[0] for a, b in itertools.pairwise(o for o in video if o[4] and 3 < o[0] - start < 5.8)]
        assert [o[3] for o in video] == sorted(o[3] for o in video)
        print(f"\ncall: sound {sound_lag * 1000:.1f} ms, picture {picture_lag * 1000:.0f} ms, worst gap "
              f"{max(gaps) * 1000:.0f} ms; camera: {camera_lag * 1000:.0f} ms")
        assert sound_lag < 0.01 and picture_lag < 0.3 < camera_lag and max(gaps) < 0.12
    asyncio.run(run())


def test_ring_and_voice_start_a_call(monkeypatch):
    monkeypatch.setattr(pace, "_calls", {})
    pace.mark_call("a", 0.05)
    assert pace.in_call("a") and not pace.in_call("b")
    time.sleep(0.06)
    assert not pace.in_call("a")
    pace.mark_call("a")
    pace.mark_call("a", 1)  # Talking never shortens the time to answer.
    assert pace._calls["a"] - time.monotonic() > 60


def test_voice_switches_the_session_to_call_mode(monkeypatch):
    monkeypatch.setattr(pace, "_calls", {})

    async def run():
        out = []
        local = {"host": "127.0.0.1", "local_key": "k" * 16, "schema": [{"code": "accessory_lock"}]}
        session = lan.LanSession({"camera_id": "cam", "local": local}, "u", lambda *a: out.append(a))
        session.packet("video", b"x", 0, True)
        assert not out  # Held in camera mode.
        session.talker.audio, session.talker.media_conv = (0, 0, 1, 0), 1 << 16
        monkeypatch.setattr(session.talker, "_run", lambda: asyncio.sleep(0))
        session.talker.write(b"\xff" * 160)
        session.packet("video", b"y", 0, True)
        session.packet("audio", b"z", 0, False)
        assert [o[1] for o in out] == [b"x", b"z"] and session.smoother.stats["mode"] == "call"
        session.smoother.close()
    asyncio.run(run())
