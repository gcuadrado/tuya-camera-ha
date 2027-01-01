"""Talk-back: Home Assistant's RTSP backchannel to a synthetic intercom's speaker."""
import asyncio
import audioop
import math
import struct
import time
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.tuya_camera.media import lan, pace, rtsp, talk
from custom_components.tuya_camera.media.cloud import MediaError
from custom_components.tuya_camera.media.crypto import open_record
from custom_components.tuya_camera.media.rtsp import BACKCHANNEL, MediaSource, RtspServer, rtp_payload
from custom_components.tuya_camera.media.runtime import MediaRuntime
from tests.test_video_start import KEY, Camera


class Intercom(Camera):
    """Adds the audio format, protocol version and speaker of the real one."""

    def __init__(self, result=1, codec=0x85, rate=0, version=b"\x02\x00\x01\x00"):
        super().__init__(starts_on=0x10003, replies=False)
        self.result, self.info, self.version = result, (codec, rate, 1, 0), version
        self.speaker, self.heard, self.on_audio_conv = [], [], 0

    def reply(self, request, cmd, payload):
        self.push(0, struct.pack("<IIIHHI", talk.MAGIC, request, 1, cmd, 0, len(payload)) + payload)

    def channel(self, conv):
        new = conv not in self.channels
        channel = super().channel(conv)
        if new and conv == 2:
            channel.receive = self.sound
        return channel

    def datagram_received(self, data, address):
        if data[4:8] != b"\x21\x12\xa4\x42" and struct.unpack_from("<I", data)[0] == 2:
            self.channel(2).input(data[:-20], int(time.monotonic() * 1000) & 0xFFFFFFFF)
            return
        super().datagram_received(data, address)

    def sound(self, record):
        plain = open_record(self.answer, record)
        head = struct.unpack_from("<8I", plain)
        self.heard.append((time.monotonic(), head, plain[32:]))

    def control(self, record):
        plain = open_record(self.answer, record)
        _, request, _, cmd, _, size = struct.unpack_from("<IIIHHI", plain)
        if len(plain) == 20 + size and cmd == 8:
            op = struct.unpack_from("<I", plain, 24)[0]
            self.speaker.append((op, request))
            if op == 0 and self.result is not None:
                self.reply(request, 8, struct.pack("<II", 0, self.result))
            return
        super().control(record)
        if self.logged_in and self.seen[-1] == 1:
            self.reply(0, 10, self.version)
            self.reply(1, 2, bytes(8) + struct.pack("<4I", *self.info))


class Client:
    """Speaks RTSP the way go2rtc does for a microphone."""

    async def open(self, port, path, require=True):
        self.url = f"rtsp://127.0.0.1:{port}{path}"
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", port)
        self.seq = 0
        self.sdp = await self.ask("DESCRIBE", self.url, {"Require": BACKCHANNEL} if require else {})
        return self.sdp

    async def ask(self, method, url, headers=None):
        self.seq += 1
        lines = [f"{method} {url} RTSP/1.0", f"CSeq: {self.seq}", *(f"{k}: {v}" for k, v in (headers or {}).items())]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        while True:
            first = await self.reader.readexactly(1)
            if first == b"$":
                size = struct.unpack("!BH", await self.reader.readexactly(3))[1]
                await self.reader.readexactly(size)
                continue
            head = (first + await self.reader.readuntil(b"\r\n\r\n")).decode()
            length = next((int(x.split(":")[1]) for x in head.split("\r\n") if x.startswith("Content-Length")), 0)
            self.status = int(head.split()[1])
            return (await self.reader.readexactly(length)).decode()

    async def play(self, talk_track=True):
        for channel, kind in ((0, "video"), (2, "audio"), *(((4, "talk"),) if talk_track else ())):
            await self.ask("SETUP", f"{self.url}/{kind}",
                           {"Transport": f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}"})
            assert self.status == 200, kind
        await self.ask("PLAY", self.url)

    async def say(self, seconds, value=0x55, channel=4):
        for i in range(int(seconds / .02)):
            packet = struct.pack("!BBHII", 0x80, 0, i, i * 160, 7) + bytes([value]) * 160
            self.writer.write(b"$" + struct.pack("!BH", channel, len(packet)) + packet)
            await asyncio.sleep(.02)


async def scene(monkeypatch, camera, act, require=True, direct=True):
    monkeypatch.setattr(talk, "IDLE_TIMEOUT", .4)
    loop = asyncio.get_running_loop()
    udp, _ = await loop.create_datagram_endpoint(lambda: camera, local_addr=("127.0.0.1", 0))
    server = await asyncio.start_server(camera.serve, "127.0.0.1", 0)
    monkeypatch.setattr(lan, "SIGNAL_PORT", server.sockets[0].getsockname()[1])
    local = {"host": "127.0.0.1", "version": "3.4", "local_key": KEY.decode(), "media_password": "media-pass",
             "schema": []}
    sessions = []

    async def factory(packet):
        session = lan.LanSession({"camera_id": "cam", "local": local}, "uid", packet)
        sessions.append(session)
        await session.connect()
        await session.start()
        return session

    source = MediaSource(factory, lambda: None)
    relay = RtspServer({"/x": source}, direct=direct)
    await relay.start()
    client = Client()
    try:
        await client.open(relay.port, "/x", require)
        sessions[0].test_source = source
        await act(client, sessions[0])
        client.writer.close()
        await asyncio.sleep(.5)
    finally:
        await relay.stop()
        await source.stop()
        udp.close()
        server.close()
    return sessions[0], client


async def test_voice_reaches_the_speaker_and_it_closes(monkeypatch, socket_enabled):
    camera = Intercom()

    async def act(client, session):
        assert "a=sendonly" in client.sdp and "/talk" in client.sdp
        await client.play()
        assert camera.speaker == []                 # watching alone never opens the speaker
        await client.say(1)
        await asyncio.sleep(1)
        assert camera.speaker == [(0, 7), (1, 0)]   # opened once, closed when the voice stopped
        await client.say(.3)
        await asyncio.sleep(.1)
        assert camera.speaker[-1] == (0, 8)         # a second talk uses a new request

    session, _ = await scene(monkeypatch, camera, act)
    assert camera.speaker[-1] == (1, 0)             # hanging up mid-talk closes it too
    assert not session.failed.is_set() or camera.speaker[-1][0] == 1
    first = [x for x in camera.heard if x[1][1] == 7]
    assert len(first) >= 20
    assert first[0][1][:6] == (talk.MAGIC, 7, 0x85, 0, 1, 0) and first[0][1][7] == 320
    assert set(b"".join(x[2] for x in first)) == {talk.gain_table(talk.DEFAULT_GAIN)[0x55]}
    assert session.trace["talk"]["peak_out"] > session.trace["talk"]["peak_in"]
    assert .5 < first[-1][0] - first[0][0] < 1.6    # real time, not a burst


async def test_microphone_joins_a_running_video_without_interrupting_it(monkeypatch, socket_enabled):
    """The phone app keeps its video and sends the microphone over a second connection."""
    camera = Intercom()

    async def act(viewer, session):
        await viewer.play(talk_track=False)
        mic = Client()
        await mic.open(int(viewer.url.rsplit(":", 1)[1].split("/")[0]), "/x")
        await mic.ask("SETUP", f"{mic.url}/talk", {"Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"})
        await mic.ask("PLAY", mic.url)
        assert mic.status == 200
        await mic.say(.6, channel=0)
        assert camera.speaker == [(0, 7)] and camera.heard
        mic.writer.close()
        await asyncio.sleep(1)
        assert camera.speaker[-1] == (1, 0)
        await viewer.ask("GET_PARAMETER", viewer.url)   # the video goes on in the same session
        assert viewer.status == 200 and not session.failed.is_set()

    await scene(monkeypatch, camera, act)


async def test_color_view_opens_the_speaker_silently_and_night_view_restarts(monkeypatch, socket_enabled):
    """Opening the speaker is what takes the real intercom out of night vision."""
    camera = Intercom()
    runtime = MediaRuntime.__new__(MediaRuntime)  # Only the viewers matter here, not the account.
    runtime.media = {}
    monkeypatch.setattr(pace, "_calls", {})

    async def act(viewer, session):
        source = session.test_source
        runtime.media["cam"] = source
        await viewer.play(talk_track=False)
        session.seamless = True  # As for every intercom, which has a smoother.
        assert not runtime.color_view("cam")
        await runtime.set_color_view("cam", False)
        assert source.session is session
        await runtime.set_color_view("cam", True)
        assert runtime.color_view("cam") and camera.speaker[0][0] == 0
        assert not pace.in_call("cam")
        await asyncio.sleep(1)
        assert camera.speaker[-1] == (1, 0)
        assert set(b"".join(x[2] for x in camera.heard)) <= {0xFF, 0x7F}
        source.factory = AsyncMock(return_value=Mock(seamless=True, failed=asyncio.Event(), close=AsyncMock(),
                                                     talker=Mock(supported=True, answered=False)))
        before = time.monotonic()
        await runtime.set_color_view("cam", False)
        assert time.monotonic() - before >= rtsp.RESTART_PAUSE  # sooner, the intercom stays in color
        assert source.session is not session and not runtime.color_view("cam")
        await viewer.ask("GET_PARAMETER", viewer.url)  # the same viewer stays connected
        assert viewer.status == 200 and source.consumers

    await scene(monkeypatch, camera, act)
    runtime.media.clear()
    with pytest.raises(MediaError):
        await runtime.set_color_view("cam", True)


async def test_pcm_devices_get_16k(monkeypatch, socket_enabled):
    camera = Intercom(codec=0x81, rate=3)

    async def act(client, session):
        await client.play()
        await client.say(.5)
    await scene(monkeypatch, camera, act)
    assert camera.heard and camera.heard[0][1][2:4] == (0x81, 3)


@pytest.mark.parametrize("result", [2, None])
async def test_refusal_or_silence_keeps_video_and_sends_stop(monkeypatch, socket_enabled, result):
    monkeypatch.setattr(talk, "REPLY_TIMEOUT", .5)
    camera = Intercom(result=result)

    async def act(client, session):
        await client.play()
        await client.say(1.2)
        assert camera.speaker == [(0, 7), (1, 0)]   # one attempt, then a pause
        assert not session.failed.is_set() and session.talker.stats["state"] == "refused"
    await scene(monkeypatch, camera, act)
    assert camera.heard == []


@pytest.mark.parametrize(("require", "direct"), [(False, True), (True, False)])
async def test_talk_is_only_for_direct_viewers_that_ask(monkeypatch, socket_enabled, require, direct):
    camera = Intercom()

    async def act(client, session):
        assert "talk" not in client.sdp
        await client.play(talk_track=False)
        await client.say(.3)
        await client.ask("SETUP", client.url + "/talk", {"Transport": "RTP/AVP/TCP;unicast;interleaved=4-5"})
    with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
        await scene(monkeypatch, camera, act, require, direct)
    assert camera.speaker == [] and camera.heard == []


def test_messages_match_the_app():
    assert talk.speaker(7, stop=False).hex() == "78563412070000000000000008000000080000000000000000000000"
    assert talk.speaker(0, stop=True).hex() == "78563412000000000000000008000000080000000000000001000000"
    assert talk.frame(7, (0x81, 3, 1, 0), 0x01020304, bytes(320))[:32].hex() == (
        "7856341207000000810000000300000001000000000000000403020140010000")


def test_rtp_payload():
    head = struct.pack("!BBHII", 0x80, 0, 1, 1, 1)
    assert rtp_payload(head + b"ab", 0) == b"ab"
    assert rtp_payload(head + b"ab", 8) is None and rtp_payload(b"\x80", 0) is None and rtp_payload(head, 0) is None
    assert rtp_payload(bytes([0xB0]) + head[1:] + b"\xbe\xde\x00\x01" + b"1234" + b"ab" + b"\x00\x02", 0) == b"ab"


def voice(level, seconds=.5):
    """A tone at this share of full scale, as mu-law."""
    return audioop.lin2ulaw(b"".join(struct.pack("<h", round(
        level * talk.FULL_SCALE * math.sin(2 * math.pi * 440 * n / 8000))) for n in range(int(8000 * seconds))), 2)


def loudness(ulaw):
    return 20 * math.log10(audioop.rms(audioop.ulaw2lin(ulaw, 2), 2) / talk.FULL_SCALE)


@pytest.mark.parametrize("gain", [0, 6, 12, 24])
def test_gain_lifts_quiet_voice_and_rounds_off_loud_voice(gain):
    table = talk.gain_table(gain)
    quiet = voice(.03)
    assert loudness(quiet.translate(table)) - loudness(quiet) == pytest.approx(gain, abs=.7)
    samples = struct.unpack("<256h", audioop.ulaw2lin(bytes(range(256)).translate(table), 2))
    before = struct.unpack("<256h", audioop.ulaw2lin(bytes(range(256)), 2))
    ordered = [after for _, after in sorted(zip(before, samples, strict=True))]
    assert ordered == sorted(ordered)                      # never folds or changes sign
    assert max(samples) <= talk.FULL_SCALE and min(samples) >= -talk.FULL_SCALE
    assert set(voice(0).translate(table)) <= {0xFF, 0x7F}  # silence stays silent


def test_gain_is_kept_per_camera_and_within_limits(monkeypatch):
    monkeypatch.setattr(talk, "_gains", {})
    talk.set_gain("a", 99)
    talk.set_gain("b", -5)
    assert talk._gains == {"a": talk.MAX_GAIN, "b": 0.0}
