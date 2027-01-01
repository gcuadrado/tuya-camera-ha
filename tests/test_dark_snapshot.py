"""Snapshots with real FFmpeg from a source that is dark at first, or always."""
import asyncio
import os
import re

import pytest

from custom_components.tuya_camera.media.rtsp import MediaSource, RtspServer
from custom_components.tuya_camera.transcoder import DARK_WINDOW, FfmpegRelay

pytestmark = pytest.mark.media


async def encode(ffmpeg, picture):
    process = await asyncio.create_subprocess_exec(
        ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", picture, "-t", "8", "-pix_fmt", "yuv420p",
        "-c:v", "libx264", "-g", "5", "-bf", "0", "-x264-params", "slices=1:sliced-threads=0", "-f", "h264", "pipe:1",
        stdout=asyncio.subprocess.PIPE)
    data, _ = await process.communicate()
    return [nal for nal in re.split(b"\x00\x00\x00\x01|\x00\x00\x01", data) if nal]


class Session:
    hevc = False

    def __init__(self, nals, packet):
        self.failed = asyncio.Event()
        self.feeder = asyncio.create_task(self.feed(nals, packet))

    async def feed(self, nals, packet):
        stamp = 0
        for nal in nals:
            picture = nal[0] & 31 in (1, 5)
            packet("video", nal, stamp, picture)
            if picture:
                stamp += 9000
                await asyncio.sleep(.1)

    async def close(self):
        self.feeder.cancel()
        await asyncio.gather(self.feeder, return_exceptions=True)


@pytest.mark.parametrize(("picture", "fast", "sessions", "bright"), [
    ("testsrc2=size=320x180:rate=10,fade=t=in:st=1.5:d=0.1", False, 1, True),
    ("testsrc2=size=320x180:rate=10", False, 1, True),
    ("color=black:size=320x180:rate=10", False, 2, False),
    ("color=black:size=320x180:rate=10", True, 1, False),
])
async def test_dark_pictures_are_skipped_but_never_lose_the_snapshot(picture, fast, sessions, bright, socket_enabled):
    ffmpeg = os.environ.get("TEST_FFMPEG_BINARY")
    if not ffmpeg:
        pytest.skip("Set TEST_FFMPEG_BINARY to run real media tests")
    nals = await encode(ffmpeg, picture)
    opened = []

    async def factory(packet):
        opened.append(Session(nals, packet))
        await asyncio.sleep(.05)
        return opened[-1]

    server = RtspServer({"/camera": MediaSource(factory, lambda: None)})
    await server.start()
    activity = []
    relay = FfmpegRelay(ffmpeg, lambda: f"rtsp://127.0.0.1:{server.port}/camera", lambda: False, activity.append,
                        fast_snapshot=fast)
    try:
        async with asyncio.timeout(DARK_WINDOW + 6):
            image = await relay.snapshot()
    finally:
        await server.stop()
    assert image and image.startswith(b"\xff\xd8")
    assert (len(image) > 4000) is bright
    assert len(opened) == sessions
    assert activity == [True, False]
    assert relay.active_processes == 0
