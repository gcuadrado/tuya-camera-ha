"""The intercom stops sending when its own screen takes the camera."""
import asyncio
import struct
import time

from custom_components.tuya_camera.media import lan, rtsp


class Session:
    seamless, audio_codec = True, "PCMU/8000/1"

    def __init__(self, packet):
        self.packet, self.failed, self.closed = packet, asyncio.Event(), False

    async def close(self):
        self.closed = True
        self.failed.set()

    def say(self, stamp):
        self.packet("video", b"\x67\x42\x00\x1f", stamp, False)
        self.packet("video", b"\x68\x01", stamp, False)
        self.packet("video", b"\x65abc", stamp, True)
        self.packet("audio", b"s" * 160, 160, False)


def drain(queue):
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def stamps(items, kind):
    return [struct.unpack_from("!I", i[1], 4)[0] for i in items if i and i[0] == kind]


def make(delay=0.0, fail=0):
    made, left = [], [fail]

    async def factory(packet):
        if made and left[0]:
            left[0] -= 1
            raise ConnectionError
        await asyncio.sleep(delay if made else 0)
        made.append(Session(packet))
        return made[-1]
    return rtsp.MediaSource(factory, lambda: None), made


async def test_viewer_keeps_its_stream_when_the_session_is_replaced(monkeypatch):
    monkeypatch.setattr(rtsp, "REPLACE_PAUSE", .1)
    source, made = make(delay=2.5, fail=1)
    queue = await source.acquire()
    made[0].say(1000)
    first = drain(queue)
    made[0].failed.set()
    await asyncio.sleep(3)
    waiting = drain(queue)
    assert len(made) == 2 and made[0].closed and source.session is made[1]
    assert waiting and None not in waiting  # Kept alive, never disconnected.
    made[1].say(400000)
    after = drain(queue)
    assert stamps(after, "video")[-1] == 400000
    assert 20000 < stamps(after, "audio")[0] - stamps(first, "audio")[0] < 30000  # Three seconds later.
    numbers = [struct.unpack_from("!H", i[1], 2)[0] for i in first + waiting + after if i[0] == "video"]
    assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))
    await source.release(queue)
    assert made[1].closed and source.session is None


async def test_gives_up_like_before_when_the_camera_is_gone(monkeypatch):
    monkeypatch.setattr(rtsp, "REPLACE_PAUSE", .05)
    source, made = make(fail=99)
    queue = await source.acquire()
    made[0].failed.set()
    await asyncio.sleep(.5)
    assert drain(queue) == [None]
    await source.release(queue)
    assert source.session is None


async def test_replacements_are_limited(monkeypatch):
    source, made = make()
    queue = await source.acquire()
    for _ in range(rtsp.MAX_REPLACED_PER_MINUTE + 3):
        made[-1].failed.set()
        await asyncio.sleep(.05)
    assert len(made) == rtsp.MAX_REPLACED_PER_MINUTE + 1 and drain(queue)[-1] is None
    await source.release(queue)


async def test_other_cameras_end_as_before():
    source, made = make()
    queue = await source.acquire()
    made[0].seamless = False
    source.monitor.cancel()
    source.monitor = asyncio.create_task(source._watch())
    made[0].failed.set()
    await asyncio.sleep(.1)
    assert drain(queue) == [None] and len(made) == 1
    await source.release(queue)


async def test_silence_is_nudged_once_then_ends_the_session(monkeypatch):
    monkeypatch.setattr(lan, "NUDGE_AFTER", .3)
    monkeypatch.setattr(lan, "REPLACE_AFTER", .9)
    local = {"host": "127.0.0.1", "local_key": "k" * 16, "schema": [{"code": "accessory_lock"}]}
    session = lan.LanSession({"camera_id": "cam", "local": local}, "u", lambda *_: None)
    session.aes_key, sent = b"k" * 16, []
    monkeypatch.setattr(session, "_channel", lambda _: type("C", (), {"send": staticmethod(sent.append)}))
    session.stats["Video"], session.last_video = 1, time.monotonic()
    session.task(session._tick())
    await asyncio.sleep(.6)
    assert len(sent) == 4 and not session.failed.is_set()
    session.last_video = time.monotonic()  # It answered.
    await asyncio.sleep(.1)
    assert session.trace["nudges_answered"] == 1
    await asyncio.wait_for(session.failed.wait(), 2)
    assert session.trace["nudges"] == 2 and session.trace["ended"] == "Camera media stalled"
    await session.close()
