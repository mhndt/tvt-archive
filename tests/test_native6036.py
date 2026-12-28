from __future__ import annotations

import importlib
import io
import itertools
import json
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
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
    payload: bytes = b"",
    *,
    stream: int,
    time_us: int = 0,
    keyframe: int = 0,
    channel: int = 2,
    index: int = 0,
) -> bytes:
    header = native6036.FRAME.pack(
        keyframe,
        frame_type,
        len(payload),
        704,
        576,
        0,
        channel,
        0,
        index,
        0x20,
        stream,
        time_us,
        0,
    )
    return inner(native6036.KIND_MEDIA, 0xFFFFFFFF, header + payload)


def pack_chunks(payload: bytes, object_id: int, size: int) -> bytes:
    chunks = [payload[i : i + size] for i in range(0, len(payload), size)]
    out = b""
    for index, chunk in enumerate(chunks, 1):
        header = struct.pack("<6I", object_id, len(chunks), len(payload), index, len(chunk), 0)
        out += b"1111" + struct.pack("<I", 4 + 24 + len(chunk)) + b"PACK" + header + chunk
    return out


class FakeDVR(threading.Thread):
    WINDOW = 25
    ALLOWED = {0x101, 0x102, 0x201, 0x203, 0x204, 0x501, 0x502, 0x507, 0x50B, 0x50C}

    def __init__(
        self,
        *,
        login_code: int | None = None,
        channels: int = 4,
        live: list[bytes] | None = None,
        ranges: tuple[tuple[int, int], ...] = ((0, 600),),
        fps: int = 25,
        slots: int = 1,
        playback_right: bool = True,
        main_live: bool = True,
        codec: bytes = b"H264",
        events: list[tuple[int, int, int]] | None = None,
        hidden: int = 0,
    ) -> None:
        super().__init__(daemon=True)
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.login_code = login_code
        self.channels = channels
        self.live = live or [SPS + b"\x65" * 40]
        self.ranges = ranges
        self.fps = fps
        self.slots = slots
        self.playback_right = playback_right
        self.main_live = main_live
        self.codec = codec
        self.events = events
        self.hidden = hidden
        self.requests: list[tuple[int, int, int, bytes]] = []
        self.connections = 0
        self.streams: dict[tuple[int, int], dict] = {}
        self.sent_video: dict[int, int] = {}
        self.changed = threading.Condition()
        self.done = threading.Event()

    def kinds(self) -> list[int]:
        return [kind for kind, *_ in self.requests]

    def recv_exact(self, conn: socket.socket, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def run(self) -> None:
        while not self.done.is_set():
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self.serve, args=(conn, self.connections), daemon=True).start()

    def serve(self, conn: socket.socket, client: int) -> None:
        lock = threading.Lock()

        def send(payload: bytes, fragment: bool = False) -> None:
            data = (
                pack_chunks(payload, 7, 500)
                if fragment
                else b"1111" + struct.pack("<I", len(payload)) + payload
            )
            with lock:
                conn.sendall(data)

        status = [0]
        with conn:
            conn.sendall(b"head" + bytes(60))
            try:
                while not self.done.is_set():
                    size = struct.unpack_from("<I", self.recv_exact(conn, 8), 4)[0]
                    if not size:
                        continue
                    payload = self.recv_exact(conn, size)
                    kind, request_id, version, length = struct.unpack_from("<IIII", payload)
                    body = payload[16 : 16 + length]
                    self.requests.append((kind, request_id, version, body))
                    if kind == 0x102:
                        break
                    self.handle(send, client, status, kind, body)
            except (EOFError, OSError):
                pass
            finally:
                with self.changed:
                    for key in [key for key in self.streams if key[0] == client]:
                        self.streams.pop(key)["open"] = False
                    self.changed.notify_all()

    def handle(self, send, client: int, status: list[int], kind: int, body: bytes) -> None:
        if kind == 0x101:
            if self.login_code is not None:
                send(inner(0x10002, 0, struct.pack("<I", self.login_code)))
                return
            reply = bytearray(0x15C)
            struct.pack_into("<H", reply, 0x50, self.channels)
            reply[0x34] = self.channels
            reply[0x8C : 0x8C + 7] = b"TD-2708"
            reply[0xB0 : 0xB0 + 5] = b"4.1.0"
            send(inner(0x10001, 0, bytes(reply)))
        elif kind == 0x501:
            mode, _, mask, _, start, stop = struct.unpack_from("<IIQQII", body)
            if mode == 2:
                events = self.events
                if events is None:
                    events = [(2, START_EPOCH + a, START_EPOCH + b) for a, b in self.ranges]
                found = [event for event in events if event[1] < stop and event[2] > start]
                entries = b"".join(struct.pack("<6I", 0, 2, t, 0, a, b) for t, a, b in found)
            else:
                entries = struct.pack("<BBHI", 20, 11, 2026, 0) + struct.pack("<BBHI", 0, 13, 1, 0)
            head = struct.pack("<4I", mode, 0, 0, 0)
            send(inner(0x50001, 0, head + entries) if entries else inner(0x50002, 0))
        elif kind == 0x502:
            _, stream, mask, _, start, stop = struct.unpack_from("<IIQQII", body)
            with self.changed:
                if len(self.streams) >= self.slots:
                    status[0] = 1002
                    return
                status[0] = 1000
                if not self.playback_right:
                    return
                state = {"ack": 0, "open": True}
                self.streams[(client, stream)] = state
            channel = (mask & -mask).bit_length() - 1
            if channel >= 32 and not mask >> (channel + 1) & 1:
                return
            threading.Thread(
                target=self.play, args=(send, stream, state, channel, start, stop), daemon=True
            ).start()
        elif kind == 0x50B:
            with self.changed:
                state = self.streams.get((client, struct.unpack_from("<I", body, 4)[0]))
                if state is not None:
                    state["ack"] = struct.unpack_from("<I", body, 0x20)[0]
                self.changed.notify_all()
        elif kind == 0x507:
            with self.changed:
                state = self.streams.pop((client, struct.unpack_from("<I", body, 4)[0]), None)
                if state is not None:
                    state["open"] = False
                self.changed.notify_all()
        elif kind == 0x50C:
            send(inner(0x50003, 0, struct.pack("<I", status[0])))
        elif kind == 0x201:
            _, main, sub, _, _ = native6036.LIVE.unpack(body)
            if main and not self.main_live:
                status[0] = 1002
                return
            status[0] = 1000
            for index, payload in enumerate(self.live):
                key = int(b"\x00\x00\x01\x65" in payload or b"\x67" in payload[:8])
                time_us = (START_EPOCH + index) * 10**6
                send(frame(1, payload, stream=0, time_us=time_us, keyframe=key, index=index))

    def play(self, send, stream: int, state: dict, channel: int, start: int, stop: int) -> None:
        index = 0

        def push(*args, fragment: bool = False, sent: bool = True, **kwargs) -> bool:
            nonlocal index
            with self.changed:
                while state["open"] and index > state["ack"] + self.WINDOW:
                    self.changed.wait(0.2)
                if not state["open"]:
                    return False
            if sent:
                send(frame(*args, stream=stream, channel=channel, index=index, **kwargs), fragment)
            index += 1
            return True

        video = 0
        try:
            for _ in range(self.hidden):
                if not push(sent=False):
                    return
            for begin, end in self.ranges:
                begin, end = max(START_EPOCH + begin, start), min(START_EPOCH + end, stop + 1)
                if end <= begin:
                    continue
                time_us = begin * 10**6
                form = struct.pack("<IIIHH", 40, 704, 576, 1, 24) + self.codec + bytes(20)
                wave = native6036.WAVE.pack(6, 1, 8000, 8000, 1, 8, 0)
                if not push(3, form, time_us=time_us) or not push(4, wave, time_us=time_us):
                    return
                for number in range((end - begin) * self.fps):
                    time_us = begin * 10**6 + number * 1_000_000 // self.fps
                    key = number % (self.fps * 2) == 0
                    data = SPS + bytes([0x65 if key else 0x41]) * 1200
                    if not push(1, data, time_us=time_us, keyframe=int(key), fragment=key):
                        return
                    video += 1
                    self.sent_video[stream] = video
                    if number % (max(1, self.fps // 5)) == 0:
                        block = (b"\x00\x01\xa0\x00" + b"\xd5" * 320) * 5
                        if not push(2, block, time_us=time_us):
                            return
            first = channel if video else 0
            send(frame(9, stream=stream, channel=first, index=index))
        except OSError:
            pass


class NativeDVRTests(unittest.TestCase):
    def client(self, dvr: FakeDVR, channel: int = 2) -> native6036.TVT6036Client:
        if not dvr.is_alive():
            dvr.start()
            self.addCleanup(dvr.done.set)
            self.addCleanup(dvr.server.close)
            self.addCleanup(lambda: self.assertLessEqual(set(dvr.kinds()), dvr.ALLOWED))
        client = native6036.TVT6036Client(
            "127.0.0.1", dvr.port, "admin", "secret", timeout=2.0, channel=channel
        )
        self.addCleanup(client.close)
        return client

    def pull(self, client, seconds: float) -> dict[tuple[str, int], int]:
        seen: dict[tuple[str, int], int] = {}
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                event = client.media_event(client.read_frame())
            except TimeoutError:
                continue
            if event is not None:
                key = (event.kind, event.stream_id)
                seen[key] = seen.get(key, 0) + 1
        return seen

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
        for code, error, text in (
            (2, native9008.TVT9008AuthError, "rejected"),
            (3, native9008.TVT9008LoginRefused, "too many connections"),
            (4, native9008.TVT9008LoginRefused, "remotely"),
        ):
            with self.subTest(code=code):
                client = self.client(FakeDVR(login_code=code))
                with self.assertRaisesRegex(error, text):
                    client.connect()
                self.assertIsNone(client.sock)

    def test_channel_selection(self) -> None:
        client = self.client(FakeDVR(channels=2), channel=2)
        with self.assertRaisesRegex(native9008.TVT9008Error, "2 channels"):
            client.connect()
        dvr = FakeDVR(channels=40)
        client = self.client(dvr, channel=39)
        client.connect()
        client.search(START, START.replace(hour=11))
        self.assertEqual(native6036.COMMAND.unpack(dvr.requests[-1][3])[2], 1 << 39)
        client.select(0)
        client.search(START, START.replace(hour=11))
        self.assertEqual(native6036.COMMAND.unpack(dvr.requests[-1][3])[2], 1)
        with self.assertRaisesRegex(native9008.TVT9008Error, "40 channels"):
            client.select(40)
        for channel, mask in ((31, 1 << 31), (32, 3 << 32), (38, 3 << 38)):
            client.select(channel)
            self.assertEqual(client.stream_mask, mask)
            client.start_playback(20 + channel, START_EPOCH, START_EPOCH + 60)
            self.assertGreater(self.pull(client, 0.3)[("video", 20 + channel)], 25)
            client.stop_playback()
        client.channel = 63
        self.assertEqual(client.stream_mask, 1 << 63)

    def test_hidden_frames_of_the_next_channel_are_skipped(self) -> None:
        dvr = FakeDVR(channels=40, hidden=5000)
        client = self.client(dvr, channel=32)
        client.connect()
        client.sock.settimeout(0.1)
        client.start_playback(11, START_EPOCH, START_EPOCH + 600)
        seen = self.pull(client, 2.0)
        self.assertEqual(seen[("bag_end", 11)], 1)
        self.assertLessEqual(dvr.sent_video[11], 100 + 2 * dvr.WINDOW)
        client = self.client(FakeDVR(hidden=5000))
        client.connect()
        client.sock.settimeout(0.1)
        client.start_playback(11, START_EPOCH, START_EPOCH + 600)
        self.assertEqual(self.pull(client, 1.0), {})

    def test_event_search_and_dates(self) -> None:
        events = [
            (0x80000002, START_EPOCH, START_EPOCH + 600),
            (0x40000004, START_EPOCH + 900, START_EPOCH + 960),
        ]
        dvr = FakeDVR(events=events)
        client = self.client(dvr)
        client.connect()
        segments = client.search(START.replace(hour=0), START.replace(hour=23), ("motion",))
        self.assertEqual(
            [(item["start"], item["seconds"], item["type"]) for item in segments],
            [("2026-11-20T10:00:00", 600, "schedule"), ("2026-11-20T10:15:00", 60, "motion")],
        )
        mode, _, mask, mask2, begin, end, _, types, _ = native6036.COMMAND.unpack(
            dvr.requests[-1][3]
        )
        self.assertEqual((mode, mask, mask2, types), (2, 4, 4, 4))
        self.assertEqual(begin, int(START.replace(hour=0).timestamp()))
        self.assertEqual(end, int(START.replace(hour=23).timestamp()))
        before = len(dvr.requests)
        self.assertEqual(len(client.search(START.replace(month=10), START.replace(day=21))), 2)
        self.assertEqual(len(dvr.requests) - before, 1)
        self.assertEqual(client.search(START.replace(month=1), START.replace(month=2)), [])
        device = (client.host, client.port)
        self.addCleanup(native6036.NARROW_SEARCH.discard, device)
        with (
            unittest.mock.patch.object(client, "_query", side_effect=TimeoutError),
            self.assertRaises(TimeoutError),
        ):
            client.search(START.replace(day=18), START.replace(day=21))
        self.assertIn(device, native6036.NARROW_SEARCH)
        before = len(dvr.requests)
        self.assertEqual(len(client.search(START.replace(day=18), START.replace(day=21))), 2)
        self.assertEqual(len(dvr.requests) - before, 3)
        self.assertEqual(client.recording_dates(), ["2026-11-20"])
        self.assertEqual(native6036.COMMAND.unpack(dvr.requests[-1][3])[2], 0)

    def test_capture_acknowledges_frames(self) -> None:
        for fps in (25, 8, 1):
            with self.subTest(fps=fps), tempfile.TemporaryDirectory() as directory:
                dvr = FakeDVR(fps=fps)
                client = self.client(dvr)
                client.connect()
                summary = client.capture(START, 20, Path(directory), request_id=11)
                audio = (Path(directory) / "audio.alaw").read_bytes()
                timing = json.loads((Path(directory) / "timing.json").read_text())
                self.assertEqual(summary.video_frames, 20 * fps)
                self.assertFalse(summary.timed_out)
                self.assertEqual(set(audio), {0xD5})
                self.assertAlmostEqual(timing["source_fps"], fps, places=2)
                acks = [
                    struct.unpack_from("<I", body, 0x20)[0]
                    for kind, _, _, body in dvr.requests
                    if kind == 0x50B
                ]
                self.assertEqual(acks, sorted(acks))
                self.assertLessEqual(max(b - a for a, b in itertools.pairwise([0, *acks])), 8)
                body = next(body for kind, _, _, body in dvr.requests if kind == 0x502)
                self.assertEqual(
                    native6036.COMMAND.unpack(body)[:6],
                    (1, 11, 4, 4, START_EPOCH, START_EPOCH + 20),
                )
                self.assertEqual(dvr.kinds()[-1], 0x507)

    def test_capture_crosses_a_gap(self) -> None:
        client = self.client(FakeDVR(ranges=((0, 5), (12, 60))))
        client.connect()
        with tempfile.TemporaryDirectory() as directory:
            summary = client.capture(START, 20, Path(directory), request_id=11)
        self.assertEqual(summary.video_frames, (5 + 8) * 25)
        self.assertAlmostEqual(summary.as_dict()["source_fps"], 25.0, places=3)

    def test_no_footage_ends_at_once(self) -> None:
        client = self.client(FakeDVR(ranges=()))
        client.connect()
        started = time.monotonic()
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(native9008.TVT9008FinalError, "No recording"),
        ):
            client.capture(START, 3600, Path(directory), request_id=11)
        self.assertLess(time.monotonic() - started, 3)

    def test_missing_playback_right_is_reported(self) -> None:
        client = self.client(FakeDVR(playback_right=False))
        client.connect()
        client.start_playback(11, START_EPOCH, START_EPOCH + 60)
        with (
            unittest.mock.patch.object(native6036, "FIRST_MEDIA_SECONDS", 0.5),
            self.assertRaisesRegex(native9008.TVT9008Error, "channel 3; check that this user"),
        ):
            self.pull(client, 5)

    def test_busy_dvr_is_retried(self) -> None:
        dvr = FakeDVR()
        first, second = self.client(dvr), self.client(dvr, channel=1)
        first.connect()
        second.connect()
        with self.assertRaises(ValueError):
            first.start_playback(9, START_EPOCH, START_EPOCH + 10)
        first.start_playback(10, START_EPOCH, START_EPOCH + 600)
        with (
            unittest.mock.patch.object(native6036, "PLAYBACK_ATTEMPTS", 1),
            self.assertRaisesRegex(native9008.TVT9008Error, "no free playback streams"),
        ):
            second.start_playback(10, START_EPOCH, START_EPOCH + 600)
        threading.Timer(0.3, first.stop_playback).start()
        second.start_playback(10, START_EPOCH, START_EPOCH + 600)
        self.assertGreater(self.pull(second, 0.5)[("video", 10)], 25)

    def test_pause_holds_the_dvr(self) -> None:
        dvr = FakeDVR()
        client = self.client(dvr)
        client.connect()
        client.start_playback(11, START_EPOCH, START_EPOCH + 600)
        first = self.pull(client, 1.0)
        self.assertEqual(first[("bag_end", 11)], 1)
        self.assertLessEqual(first[("video", 11)], 100 + dvr.WINDOW)
        self.assertEqual(self.pull(client, 0.5), {})
        held = dvr.sent_video[11]
        client.continue_playback(11)
        self.assertGreater(self.pull(client, 1.0)[("video", 11)], 90)
        self.assertGreater(dvr.sent_video[11], held + 90)

    def test_seek_on_the_same_connection(self) -> None:
        client = self.client(FakeDVR())
        client.connect()
        client.start_playback(11, START_EPOCH, START_EPOCH + 600)
        self.pull(client, 0.3)
        client.stop_playback()
        client.start_playback(12, START_EPOCH + 300, START_EPOCH + 600)
        times = []
        while len(times) < 30:
            event = client.media_event(client.read_frame())
            if event is not None and event.kind == "video" and event.stream_id == 12:
                times.append(event.pts_us)
        self.assertEqual(times[0], (START_EPOCH + 300) * 10**6)
        client.stop_playback()
        client.settle()
        self.assertEqual(self.pull(client, 0.3), {})

    def test_live_start_and_stop(self) -> None:
        dvr = FakeDVR()
        client = self.client(dvr)
        client.connect()
        self.assertTrue(client.start_live())
        event = None
        while event is None or event.kind != "video":
            event = client.media_event(client.read_frame())
        self.assertEqual((event.stream_id, event.keyframe, event.width), (0, True, 704))
        client.stop_live()
        client.recording_dates()
        live = [(kind, body) for kind, _, _, body in dvr.requests if kind in (0x201, 0x203)]
        self.assertEqual(native6036.LIVE.unpack(live[0][1]), (0, 4, 0, 0, 4))
        self.assertEqual(native6036.LIVE.unpack(live[1][1]), (0, 0, 0, 0, 0))
        client = self.client(FakeDVR(main_live=False))
        client.connect()
        self.assertFalse(client.start_live())
        self.assertTrue(client.start_live(sub_stream=True))

    def test_foreign_codec_is_reported(self) -> None:
        client = self.client(FakeDVR(codec=b"H265"))
        client.connect()
        client.start_playback(11, START_EPOCH, START_EPOCH + 60)
        with self.assertRaisesRegex(native9008.TVT9008Error, "DVR records H265"):
            self.pull(client, 2)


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
