from __future__ import annotations

import importlib
import io
import json
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "tvt_archive" / "bridge"))
native9008 = importlib.import_module("native9008")
native6036 = importlib.import_module("native6036")

START = datetime(2026, 11, 20, 10, 0, 0)
START_EPOCH = int(START.timestamp())
SPS = b"\x00\x00\x00\x01\x67\x42\x00\x1f"


def inner(kind: int, request_id: int, body: bytes = b"") -> bytes:
    return struct.pack("<IIII", kind, request_id, 1, len(body)) + body


def frame(
    frame_type: int,
    payload: bytes,
    *,
    stream: int,
    time_us: int,
    keyframe: int = 0,
    channel: int = 2,
    attrib: int = 0,
) -> bytes:
    header = native6036.FRAME.pack(
        keyframe, frame_type, len(payload), 704, 576, 0, channel, 0, 0, attrib, stream, time_us, 0
    )
    return inner(native6036.KIND_MEDIA, 0, header + payload)


def pack_chunks(payload: bytes, object_id: int, size: int) -> bytes:
    chunks = [payload[i : i + size] for i in range(0, len(payload), size)]
    out = b""
    for index, chunk in enumerate(chunks, 1):
        header = struct.pack("<6I", object_id, len(chunks), len(payload), index, len(chunk), 0)
        out += b"1111" + struct.pack("<I", 4 + 24 + len(chunk)) + b"PACK" + header + chunk
    return out


class FakeDVR(threading.Thread):
    def __init__(
        self,
        *,
        login_code: int | None = None,
        channels: int = 4,
        live: list[bytes] | None = None,
        playback_result: int = 1000,
    ) -> None:
        super().__init__(daemon=True)
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.login_code = login_code
        self.channels = channels
        self.requests: list[tuple[int, int, int, bytes]] = []
        self.paused = threading.Event()
        self.total_video = 260
        self.done = threading.Event()
        self.live = live or [SPS + b"\x65" * 40]
        self.playback_result = playback_result

    def send(self, conn: socket.socket, payload: bytes, *, fragment: bool = False) -> None:
        if fragment:
            conn.sendall(pack_chunks(payload, 7, 500))
        else:
            conn.sendall(b"1111" + struct.pack("<I", len(payload)) + payload)

    def recv_exact(self, conn: socket.socket, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def run(self) -> None:
        conn, _ = self.server.accept()
        with conn:
            greeting = bytearray(64)
            greeting[:4] = b"head"
            conn.sendall(bytes(greeting))
            try:
                while not self.done.is_set():
                    magic = self.recv_exact(conn, 8)
                    size = struct.unpack_from("<I", magic, 4)[0]
                    if not size:
                        continue
                    payload = self.recv_exact(conn, size)
                    kind, request_id, version, length = struct.unpack_from("<IIII", payload)
                    body = payload[16 : 16 + length]
                    self.requests.append((kind, request_id, version, body))
                    self.handle(conn, kind, request_id, body)
            except (EOFError, OSError):
                pass

    def handle(self, conn: socket.socket, kind: int, request_id: int, body: bytes) -> None:
        if kind == native6036.KIND_LOGIN:
            if self.login_code is not None:
                self.send(conn, inner(0x10002, 0, struct.pack("<I", self.login_code)))
                return
            reply = bytearray(0x15C)
            struct.pack_into("<H", reply, 0x50, self.channels)
            reply[0x34] = self.channels
            reply[0x8C : 0x8C + 7] = b"TD-2708"
            reply[0xB0 : 0xB0 + 5] = b"4.1.0"
            self.send(conn, inner(0x10001, 0, bytes(reply)))
        elif kind == native6036.KIND_SEARCH:
            mode = struct.unpack_from("<I", body)[0]
            head = struct.pack("<4I", mode, 0, 0, 0)
            if mode == 2:
                entries = struct.pack("<6I", 0, 2, 2, 0, START_EPOCH, START_EPOCH + 600)
                entries += struct.pack("<6I", 0, 2, 4, 0, START_EPOCH + 900, START_EPOCH + 960)
            else:
                entries = struct.pack("<BBHI", 20, 11, 2026, 0) + struct.pack("<BBHI", 0, 13, 1, 0)
            self.send(conn, inner(0x50001, 0, head + entries))
        elif kind == native6036.KIND_PLAYBACK_SYNC:
            self.send(conn, inner(0x50003, 0, struct.pack("<I", self.playback_result)))
            if self.playback_result != 1000:
                return
            self.stream = self.playback_stream
            self.sent = 0
            self.pump(conn)
        elif kind == native6036.KIND_PLAYBACK:
            self.playback_stream = struct.unpack_from("<I", body, 4)[0]
        elif kind == native6036.KIND_PAUSE:
            self.paused.set()
        elif kind == native6036.KIND_RESUME:
            self.paused.clear()
            self.pump(conn)
        elif kind == native6036.KIND_LIVE_START:
            for index, payload in enumerate(self.live):
                self.send(
                    conn,
                    frame(
                        1,
                        payload,
                        stream=0,
                        time_us=(START_EPOCH + index) * 10**6,
                        keyframe=int(b"\x00\x00\x01\x65" in payload or b"\x67" in payload[:8]),
                    ),
                )

    def pump(self, conn: socket.socket) -> None:
        stream = self.stream
        if self.sent == 0:
            wave = native6036.WAVE.pack(7, 1, 8000, 8000, 1, 8, 0)
            self.send(conn, frame(4, wave, stream=stream, time_us=START_EPOCH * 10**6))
        while self.sent < self.total_video and not self.paused.is_set():
            time_us = START_EPOCH * 10**6 + self.sent * 40_000
            video = SPS + bytes([0x65 if self.sent % 25 == 0 else 0x41]) * 3000
            self.send(
                conn,
                frame(1, video, stream=stream, time_us=time_us, keyframe=int(self.sent % 25 == 0)),
                fragment=self.sent % 10 == 0,
            )
            audio = (b"\x00\x01\xa0\x00" + b"\xff" * 320) * 2
            self.send(conn, frame(2, audio, stream=stream, time_us=time_us))
            self.sent += 1
            if self.sent % native6036.BAG_FRAMES == 0:
                time.sleep(0.05)
        if self.sent >= self.total_video:
            self.send(conn, frame(9, b"", stream=stream, time_us=0))


class NativeDVRTests(unittest.TestCase):
    def client(self, dvr: FakeDVR, channel: int = 2) -> native6036.TVT6036Client:
        dvr.start()
        self.addCleanup(dvr.done.set)
        self.addCleanup(dvr.server.close)
        client = native6036.TVT6036Client(
            "127.0.0.1", dvr.port, "admin", "secret", timeout=2.0, channel=channel
        )
        self.addCleanup(client.close)
        return client

    def test_login_body_and_device_info(self) -> None:
        dvr = FakeDVR()
        client = self.client(dvr)
        client.connect()
        kind, _, version, body = dvr.requests[0]
        self.assertEqual((kind, version, len(body)), (0x101, 1, 0x78))
        self.assertEqual(struct.unpack_from("<I", body, 0)[0], 5)
        self.assertEqual(body[0x08:0x0E], b"admin\x00")
        self.assertEqual(body[0x2C:0x33], b"secret\x00")
        self.assertEqual(struct.unpack_from("<I", body, 0x74)[0], 4)
        self.assertEqual(client.info["channels"], 4)
        self.assertEqual(client.info["name"], "TD-2708")
        self.assertEqual(client.info["firmware"], "4.1.0")

    def test_login_failures(self) -> None:
        for code, error in ((2, native9008.TVT9008AuthError), (3, native9008.TVT9008LoginRefused)):
            with self.subTest(code=code):
                client = self.client(FakeDVR(login_code=code))
                with self.assertRaises(error):
                    client.connect()
                self.assertIsNone(client.sock)

    def test_channel_out_of_range(self) -> None:
        client = self.client(FakeDVR(channels=2), channel=2)
        with self.assertRaisesRegex(native9008.TVT9008Error, "2 channels"):
            client.connect()

    def test_event_search_and_dates(self) -> None:
        dvr = FakeDVR()
        client = self.client(dvr)
        client.connect()
        segments = client.search(START.replace(hour=0), START.replace(hour=23), ("motion",))
        self.assertEqual(
            [(item["start"], item["seconds"], item["type"]) for item in segments],
            [("2026-11-20T10:00:00", 600, "schedule"), ("2026-11-20T10:15:00", 60, "motion")],
        )
        _, _, _, body = dvr.requests[-1]
        mode, _, mask, mask2, begin, end, _, types, _ = native6036.COMMAND.unpack(body)
        self.assertEqual((mode, mask, mask2, types), (2, 4, 4, 4))
        self.assertEqual(begin, int(START.replace(hour=0).timestamp()))
        self.assertEqual(end, int(START.replace(hour=23).timestamp()))
        before = len(dvr.requests)
        week = client.search(START.replace(day=18), START.replace(day=21))
        self.assertEqual(len(dvr.requests) - before, 3)
        self.assertEqual(len(week), 2)
        self.assertEqual(client.recording_dates(), ["2026-11-20"])
        self.assertEqual(native6036.COMMAND.unpack(dvr.requests[-1][3])[2], 0)

    def test_capture_paces_with_pause_and_resume(self) -> None:
        dvr = FakeDVR()
        client = self.client(dvr)
        client.connect()
        with tempfile.TemporaryDirectory() as directory:
            summary = client.capture(START, 10, Path(directory), request_id=11)
            video = (Path(directory) / "video.h264").read_bytes()
            audio = (Path(directory) / "audio.alaw").read_bytes()
            timing = json.loads((Path(directory) / "timing.json").read_text())
        self.assertGreaterEqual(summary.video_frames, 250)
        self.assertEqual(
            summary.keyframes, len([i for i in range(summary.video_frames) if i % 25 == 0])
        )
        self.assertTrue(video.startswith(SPS))
        self.assertTrue(summary.has_audio)
        self.assertEqual(set(audio), {0xD5})
        self.assertAlmostEqual(timing["source_fps"], 25.0, places=3)
        kinds = [kind for kind, *_ in dvr.requests]
        self.assertIn(native6036.KIND_PAUSE, kinds)
        self.assertIn(native6036.KIND_RESUME, kinds)
        playback = next(
            body for kind, _, _, body in dvr.requests if kind == native6036.KIND_PLAYBACK
        )
        self.assertEqual(
            native6036.COMMAND.unpack(playback)[:6], (1, 11, 4, 4, START_EPOCH, START_EPOCH + 10)
        )
        self.assertEqual(kinds[-1], native6036.KIND_PLAYBACK_STOP)

    def test_playback_start_result(self) -> None:
        client = self.client(FakeDVR(playback_result=1002))
        client.connect()
        with self.assertRaises(ValueError):
            client.start_playback(9, START_EPOCH, START_EPOCH + 10)
        client.start_playback(10, START_EPOCH, START_EPOCH + 10)
        with self.assertRaisesRegex(native9008.TVT9008Error, "no free playback streams"):
            client.wait_playback_started(10, 2.0)

    def test_live_start_and_stop(self) -> None:
        dvr = FakeDVR()
        client = self.client(dvr)
        client.connect()
        client.start_live()
        event = None
        deadline = time.monotonic() + 2
        while event is None or event.kind != "video":
            self.assertLess(time.monotonic(), deadline)
            try:
                event = client.media_event(client.read_frame())
            except TimeoutError:
                continue
        self.assertEqual((event.stream_id, event.keyframe, event.width), (0, True, 704))
        client.stop_live()
        time.sleep(0.1)
        live = [(kind, body) for kind, _, _, body in dvr.requests if kind in (0x201, 0x203)]
        self.assertEqual(native6036.LIVE.unpack(live[0][1]), (0, 4, 0, 0, 4))
        self.assertEqual(native6036.LIVE.unpack(live[1][1]), (0, 0, 0, 0, 0))


class CodecTests(unittest.TestCase):
    def test_g711(self) -> None:
        self.assertEqual(native6036._linear_to_alaw(0), 0xD5)
        self.assertEqual(native6036._linear_to_alaw(-1), 0x55)
        self.assertEqual(native6036._linear_to_alaw(32767), 0xAA)
        self.assertEqual(native6036._linear_to_alaw(-32768), 0x2A)
        self.assertEqual(native6036._ulaw_to_linear(0xFF), 0)
        self.assertEqual(native6036._ulaw_to_linear(0x80), 32124)
        self.assertEqual(native6036.ULAW_TO_ALAW[0xFF], 0xD5)
        self.assertEqual(native6036.pcm16_to_alaw(struct.pack("<hh", 0, -32768)), b"\xd5\x2a")

    def test_audio_samples(self) -> None:
        block = b"\x00\x01\xa0\x00" + bytes(range(64)) * 5
        self.assertEqual(native6036.audio_samples(block * 3), bytes(range(64)) * 15)
        self.assertEqual(native6036.audio_samples(b"\xd5" * 320), b"\xd5" * 320)

    def test_reader_skips_greeting_and_joins_pack_chunks(self) -> None:
        payload = inner(0x50001, 0, bytes(range(256)) * 4)
        greeting = b"head" + bytes(60)
        stream = io.BytesIO(greeting + pack_chunks(payload, 9, 300) + b"1111\x00\x00\x00\x00")
        reader = native6036.DVRObjectReader(stream)
        self.assertEqual(reader.read_object(), (payload, True, 9))
        self.assertIsNone(reader.read_object())


if __name__ == "__main__":
    unittest.main()
