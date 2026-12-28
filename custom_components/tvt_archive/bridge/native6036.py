from __future__ import annotations

import collections
import dataclasses
import socket
import struct
import threading
import time
import uuid
from datetime import datetime

from native9008 import (
    HEAD_MAGIC,
    HEAD_SIZE,
    LOGIN_CREDENTIAL_CODES,
    LOGIN_FAIL_REASONS,
    LOGIN_REPLY_SECONDS,
    MAX_NORMAL_FRAME,
    OUTER_MAGIC,
    REC_TYPES,
    ApplicationObjectReader,
    InnerFrame,
    MediaEvent,
    TVT9008AuthError,
    TVT9008Client,
    TVT9008Error,
    TVT9008FinalError,
    TVT9008LoginRefused,
    TVT9008LoginStalled,
    _outer,
)

DVR_PORT = 6036
HEADER_VERSION = 1
PACK_MAGIC = b"PACK"

KIND_LOGIN = 0x101
KIND_LOGOUT = 0x102
KIND_LIVE_START = 0x201
KIND_LIVE_STOP = 0x203
KIND_KEYFRAME = 0x204
KIND_SEARCH = 0x501
KIND_PLAYBACK = 0x502
KIND_PLAYBACK_STOP = 0x507
KIND_PLAYBACK_ACK = 0x50B
KIND_PLAYBACK_SYNC = 0x50C
KIND_MEDIA = 0x0A000001
KIND_BAG_END = 0x7FFF0002

REPLY_LOGIN = 0x10001
REPLY_LOGIN_FAILED = 0x10002
REPLY_SEARCH = 0x50001
REPLY_SEARCH_FAILED = 0x50002
REPLY_PLAYBACK = 0x50003

LOGIN_REQUEST_ID = 1
LOGIN_BODY_SIZE = 0x78
LOGIN_CONNECT_TYPE = 5
LOGIN_PROTOCOL = 4
PLAYBACK_SYNC_ID = 0x4D2
PLAYBACK_START_SECONDS = 20.0
PLAYBACK_ATTEMPTS = 3
FIRST_MEDIA_SECONDS = 30.0
PLAYBACK_STARTED = 1000
PLAYBACK_NO_CAPACITY = 1002
FIRST_STREAM_ID = 10
SEARCH_SECONDS = 60.0
SEARCH_DAY = 86400
BAG_FRAMES = 100
ACK_FRAMES = 8
SETTLE_SECONDS = 0.2

SEARCH_DATE = 0
SEARCH_EVENT = 2
REC_TYPE_BITS = {1: "manual", 2: "schedule", 4: "motion", 8: "sensor"}
ALL_REC_TYPES = 0xF

COMMAND = struct.Struct("<IIQQIIIII")
LIVE = struct.Struct("<IQQQQ")
FRAME = struct.Struct("<11I2q")
WAVE = struct.Struct("<HHIIHHH")
FRAME_VIDEO, FRAME_AUDIO, FRAME_VIDEO_FORMAT, FRAME_AUDIO_FORMAT, FRAME_END = 1, 2, 3, 4, 9
WAVE_PCM, WAVE_ALAW, WAVE_ULAW = 1, 6, 7
AUDIO_RATE = 8000
AUDIO_BLOCK, AUDIO_PREFIX = 324, 4
FOREIGN_CODECS = ("H265", "HEVC", "HVC1", "HEV1", "MP4V", "FMP4", "XVID", "DIVX", "MJPG", "JPEG")
LOGIN_REFUSED = {
    **LOGIN_FAIL_REASONS,
    4: "this user may not log in remotely, is bound to another computer, or was disconnected",
}
NARROW_SEARCH: set[tuple[str, int]] = set()
SPILL_CHANNEL = 32
SKIP_FRAMES = 100
MAX_SKIP_FRAMES = 1 << 20
MASK64 = (1 << 64) - 1


@dataclasses.dataclass
class _Stream:
    started: float
    frames: int = 0
    last: int = 0
    acked: int = 0
    skip: int = 0
    held: bool = False
    seen: bool = False


def _linear_to_alaw(sample: int) -> int:
    sample >>= 3
    if sample >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        sample = -sample - 1
    for segment, end in enumerate((0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)):
        if sample <= end:
            shift = 1 if segment < 2 else segment
            return ((segment << 4) | ((sample >> shift) & 0x0F)) ^ mask
    return 0x7F ^ mask


def _ulaw_to_linear(value: int) -> int:
    value = ~value & 0xFF
    magnitude = (((value & 0x0F) << 3) + 0x84) << ((value & 0x70) >> 4)
    return 0x84 - magnitude if value & 0x80 else magnitude - 0x84


ULAW_TO_ALAW = bytes(_linear_to_alaw(_ulaw_to_linear(value)) for value in range(256))
_PCM_TO_ALAW: bytes | None = None


def pcm16_to_alaw(data: bytes) -> bytes:
    global _PCM_TO_ALAW
    if _PCM_TO_ALAW is None:
        _PCM_TO_ALAW = bytes(
            _linear_to_alaw(value - 0x10000 if value & 0x8000 else value)
            for value in range(0x10000)
        )
    samples = memoryview(data[: len(data) & ~1]).cast("H")
    return bytes(_PCM_TO_ALAW[sample] for sample in samples)


def audio_samples(data: bytes) -> bytes:
    if not data or len(data) % AUDIO_BLOCK:
        return data
    return b"".join(
        data[offset + AUDIO_PREFIX : offset + AUDIO_BLOCK]
        for offset in range(0, len(data), AUDIO_BLOCK)
    )


def _text(body: bytes, offset: int, size: int) -> str:
    return body[offset : offset + size].split(b"\x00", 1)[0].decode(errors="replace").strip()


def device_info(body: bytes) -> dict[str, object]:
    if len(body) < 0x54:
        raise TVT9008Error(f"Short login reply ({len(body)} bytes)")
    channels = struct.unpack_from("<H", body, 0x50)[0] or body[0x34]
    return {
        "channels": channels,
        "local_channels": body[0x34],
        "name": _text(body, 0x8C, 36),
        "firmware": _text(body, 0xB0, 36),
        "hardware": _text(body, 0x114, 36),
    }


def login_body(username: str, password: str) -> bytes:
    user, secret = username.encode("utf-8"), password.encode("utf-8")
    if not user or len(user) > 35:
        raise ValueError("Username must contain 1-35 UTF-8 bytes")
    if not secret or len(secret) > 35:
        raise ValueError("Password must contain 1-35 UTF-8 bytes")
    body = bytearray(LOGIN_BODY_SIZE)
    struct.pack_into("<I", body, 0, LOGIN_CONNECT_TYPE)
    body[0x08 : 0x08 + len(user)] = user
    body[0x2C : 0x2C + len(secret)] = secret
    body[0x6C:0x72] = uuid.getnode().to_bytes(6, "big")
    struct.pack_into("<I", body, 0x74, LOGIN_PROTOCOL)
    return bytes(body)


def type_mask(types: tuple[str, ...]) -> int:
    bits = {name: bit for bit, name in REC_TYPE_BITS.items()}
    return sum(bits[name] for name in set(types) if name in bits) or ALL_REC_TYPES


class DVRObjectReader(ApplicationObjectReader):
    def read_object(self) -> tuple[bytes, bool, int | None] | None:
        while True:
            self._expire_fragments()
            self._fill(8)
            magic = bytes(self.buffer[:4])
            if magic == HEAD_MAGIC:
                self._fill(HEAD_SIZE)
                del self.buffer[:HEAD_SIZE]
                continue
            if magic != OUTER_MAGIC:
                raise TVT9008Error(f"Unexpected outer magic {magic!r}")
            declared = struct.unpack_from("<I", self.buffer, 4)[0]
            if declared == 0:
                del self.buffer[:8]
                return None
            self._fill(12)
            if self.buffer[8:12] == PACK_MAGIC:
                self._fill(36)
                assembled = self._read_chunk(12, 36)
                if assembled is not None:
                    return assembled
                continue
            if declared < 16 or declared > MAX_NORMAL_FRAME:
                raise TVT9008Error(f"Invalid normal object length {declared}")
            self._fill(8 + declared)
            del self.buffer[:8]
            return self.read_exact(declared), False, None


class TVT6036Client(TVT9008Client):
    end_is_final = True

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        timeout: float = 8.0,
        channel: int = 0,
    ) -> None:
        super().__init__(host, port, username, password, timeout=timeout)
        self.channel = channel
        self.info: dict[str, object] = {}
        self._streams: dict[int, _Stream] = {}
        self._pending: collections.deque[InnerFrame] = collections.deque()
        self._live = False
        self._audio: tuple[int, int, int, int] | None = None

    @property
    def mask(self) -> int:
        return 1 << self.channel

    @property
    def stream_mask(self) -> int:
        spill = self.mask << 1 if self.channel >= SPILL_CHANNEL else 0
        return (self.mask | spill) & MASK64

    def select(self, channel: int) -> None:
        if not 0 <= channel < int(self.info["channels"]):
            raise TVT9008FinalError(
                f"DVR has {self.info['channels']} channels; channel {channel + 1} is out of range"
            )
        self.channel = channel

    def connect(self) -> None:
        if self.sock is not None:
            return
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(self.timeout)
        self.sock = sock
        self.reader = DVRObjectReader(sock)
        try:
            self.send(KIND_LOGIN, LOGIN_REQUEST_ID, login_body(self.username, self.password))
            try:
                reply = self.wait_for(
                    (REPLY_LOGIN, REPLY_LOGIN_FAILED),
                    None,
                    max(self.timeout, LOGIN_REPLY_SECONDS),
                )
            except TimeoutError as error:
                raise TVT9008LoginStalled(
                    "DVR accepted the connection but did not answer the login"
                ) from error
            if reply.kind == REPLY_LOGIN_FAILED:
                code = struct.unpack_from("<I", reply.body)[0] if len(reply.body) >= 4 else 0
                if code in LOGIN_CREDENTIAL_CODES:
                    raise TVT9008AuthError(f"DVR rejected the login (code {code})")
                reason = LOGIN_REFUSED.get(code, "refused")
                raise TVT9008LoginRefused(f"Login failed: {reason} (code {code})")
            self.info = device_info(reply.body)
            self.select(self.channel)
            sock.settimeout(0.75)
            self._heartbeat_stop.clear()
            self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
            self._heartbeat_thread.start()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.sock is not None and self._heartbeat_thread is not None:
            try:
                self.send(KIND_LOGOUT, 0)
            except (OSError, TVT9008Error):
                pass
        self._streams.clear()
        self._pending.clear()
        self._live = False
        super().close()

    def send(self, kind: int, request_id: int, body: bytes = b"") -> None:
        with self._send_lock:
            if self.sock is None:
                raise TVT9008Error("Client is not connected")
            self.sock.sendall(
                _outer(struct.pack("<IIII", kind, request_id, HEADER_VERSION, len(body)) + body)
            )

    def read_frame(self) -> InnerFrame | None:
        if self._pending:
            return self._pending.popleft()
        try:
            frame = super().read_frame()
        except TimeoutError:
            self._check_silence()
            self._skip_hidden()
            raise
        if frame is None or frame.kind != KIND_MEDIA or len(frame.body) < FRAME.size:
            self._check_silence()
            return frame
        frame_type = struct.unpack_from("<I", frame.body, 4)[0]
        index, _, stream_id = struct.unpack_from("<3I", frame.body, 0x20)
        stream = self._streams.get(stream_id)
        if stream is None:
            return frame
        stream.seen = True
        if frame_type == FRAME_END:
            return frame
        stream.last = index
        if stream.held:
            return frame
        if frame_type == FRAME_VIDEO:
            stream.frames += 1
            if stream.frames >= BAG_FRAMES:
                stream.held = True
                self._pending.append(InnerFrame(KIND_BAG_END, stream_id, HEADER_VERSION, b""))
                return frame
        if stream.skip or index - stream.acked >= ACK_FRAMES:
            stream.skip = 0
            self._acknowledge(stream_id, stream)
        return frame

    def _skip_hidden(self) -> None:
        if self.channel < SPILL_CHANNEL:
            return
        for stream_id, stream in self._streams.items():
            if not stream.held:
                stream.skip = min(max(SKIP_FRAMES, 4 * stream.skip), MAX_SKIP_FRAMES)
                stream.last += stream.skip
                self._acknowledge(stream_id, stream)

    def _check_silence(self) -> None:
        now = time.monotonic()
        for stream in self._streams.values():
            if not stream.seen and now - stream.started > FIRST_MEDIA_SECONDS:
                raise TVT9008FinalError(
                    f"DVR sent nothing for channel {self.channel + 1}; "
                    "check that this user may play it back"
                )

    def _acknowledge(self, stream_id: int, stream: _Stream) -> None:
        stream.acked = stream.last
        self._control(KIND_PLAYBACK_ACK, stream_id, stream.last)

    def _control(self, kind: int, stream: int, value: int = 0) -> None:
        self.send(kind, stream, COMMAND.pack(0, stream, 0, 0, 0, 0, value, 0, 0))

    def _query(self, mode: int, start: int = 0, stop: int = 0, types: int = 0) -> bytes | None:
        mask = 0 if mode == SEARCH_DATE else self.mask
        self.send(KIND_SEARCH, mode, COMMAND.pack(mode, mode, mask, mask, start, stop, 0, types, 0))
        reply = self.wait_for(
            (REPLY_SEARCH, REPLY_SEARCH_FAILED), None, max(self.timeout, SEARCH_SECONDS)
        )
        return reply.body if reply.kind == REPLY_SEARCH else None

    def search(
        self, start: datetime, stop: datetime, types: tuple[str, ...] = REC_TYPES
    ) -> list[dict[str, object]]:
        if stop <= start:
            raise ValueError("Search stop must be after start")
        mask = type_mask(types)
        found: dict[tuple[int, int], int] = {}
        cursor, last = int(start.timestamp()), int(stop.timestamp())
        device = (self.host, self.port)
        while cursor < last:
            span = min(last, cursor + SEARCH_DAY) if device in NARROW_SEARCH else last
            try:
                body = self._query(SEARCH_EVENT, cursor, span, mask) or b""
            except TimeoutError:
                if span - cursor > SEARCH_DAY:
                    NARROW_SEARCH.add(device)
                raise
            for offset in range(16, len(body) - 23, 24):
                _, _, kind, _, begin, end = struct.unpack_from("<6I", body, offset)
                if end > begin:
                    key = (begin, kind & ALL_REC_TYPES)
                    found[key] = max(end, found.get(key, 0))
            cursor = span
        return [
            {
                "start": datetime.fromtimestamp(begin).isoformat(timespec="seconds"),
                "stop": datetime.fromtimestamp(end).isoformat(timespec="seconds"),
                "seconds": end - begin,
                "type": REC_TYPE_BITS.get(kind, "unknown"),
            }
            for (begin, kind), end in sorted(found.items())
        ]

    def recording_dates(self) -> list[str]:
        body = self._query(SEARCH_DATE)
        dates = set()
        for offset in range(16, len(body or b"") - 7, 8):
            day, month, year = struct.unpack_from("<BBH", body, offset)
            if 1 <= day <= 31 and 1 <= month <= 12 and year >= 1970:
                dates.add(f"{year:04d}-{month:02d}-{day:02d}")
        return sorted(dates)

    def record_types(self) -> tuple[str, ...]:
        return tuple(REC_TYPE_BITS.values())

    def recorder(self) -> None:
        return None

    def wifi(self) -> None:
        return None

    def clock_rule(self) -> None:
        return None

    def start_playback(
        self, request_id: int, start_epoch: int, stop_epoch: int, *, backup: bool = False
    ) -> None:
        if request_id < FIRST_STREAM_ID:
            raise ValueError(f"DVR playback stream IDs start at {FIRST_STREAM_ID}")
        mask = self.stream_mask
        body = COMMAND.pack(1, request_id, mask, mask, start_epoch, stop_epoch, 0, ALL_REC_TYPES, 0)
        for attempt in range(PLAYBACK_ATTEMPTS):
            if attempt:
                time.sleep(1.0)
            self._streams[request_id] = _Stream(time.monotonic())
            self.send(KIND_PLAYBACK, request_id, body)
            result = self._start_result()
            if result == PLAYBACK_STARTED:
                self._streams[request_id].started = time.monotonic()
                return
            del self._streams[request_id]
            if result != PLAYBACK_NO_CAPACITY:
                raise TVT9008Error(f"DVR refused playback ({result})")
        raise TVT9008Error("DVR has no free playback streams; stop playback elsewhere")

    def _start_result(self) -> int:
        self.send(KIND_PLAYBACK_SYNC, PLAYBACK_SYNC_ID)
        held: list[InnerFrame] = []
        try:
            while True:
                frame = self.wait_for(
                    (REPLY_PLAYBACK, KIND_MEDIA, KIND_BAG_END), None, PLAYBACK_START_SECONDS
                )
                if frame.kind == REPLY_PLAYBACK:
                    return struct.unpack_from("<I", frame.body)[0] if len(frame.body) >= 4 else 0
                held.append(frame)
        finally:
            self._pending.extendleft(reversed(held))

    def wait_playback_started(self, request_id: int, timeout: float) -> None:
        pass

    def continue_playback(self, request_id: int) -> None:
        stream = self._streams.get(request_id)
        if stream is not None:
            stream.held = False
            stream.frames = 0
            self._acknowledge(request_id, stream)

    def stop_playback(self) -> None:
        for stream in list(self._streams):
            try:
                self._control(KIND_PLAYBACK_STOP, stream)
            except (OSError, TVT9008Error):
                pass
        self._streams.clear()

    def settle(self) -> None:
        if self.sock is None:
            return
        timeout = self.sock.gettimeout()
        deadline = time.monotonic() + 10 * SETTLE_SECONDS
        self.sock.settimeout(SETTLE_SECONDS)
        try:
            while time.monotonic() < deadline:
                self.read_frame()
        except TimeoutError:
            pass
        finally:
            self.sock.settimeout(timeout)
        self._pending.clear()

    def start_live(self, *, sub_stream: bool = False, audio: bool = True) -> bool:
        self.stop_live()
        mask = self.stream_mask
        main, sub = (0, mask) if sub_stream else (mask, 0)
        self.send(KIND_LIVE_START, 0, LIVE.pack(0, main, sub, 0, mask if audio else 0))
        self._live = True
        return self._start_result() == PLAYBACK_STARTED

    def stop_live(self) -> None:
        if self._live:
            self.send(KIND_LIVE_STOP, 0, LIVE.pack(0, 0, 0, 0, 0))
            self._live = False

    def request_keyframe(self) -> None:
        self.send(KIND_KEYFRAME, 0, LIVE.pack(0, self.mask, self.mask, 0, 0))

    def _audio_payload(self, data: bytes) -> bytes | None:
        if self._audio is None:
            return None
        tag, channels, rate, bits = self._audio
        if channels != 1 or rate != AUDIO_RATE:
            return None
        if tag == WAVE_ALAW:
            return data
        if tag == WAVE_ULAW:
            return data.translate(ULAW_TO_ALAW)
        if tag == WAVE_PCM and bits == 16:
            return pcm16_to_alaw(data)
        return None

    def media_event(self, frame: InnerFrame | None) -> MediaEvent | None:
        if frame is None:
            return None
        if frame.kind == KIND_BAG_END:
            return MediaEvent("bag_end", frame.request_id)
        if frame.kind != KIND_MEDIA:
            return None
        if len(frame.body) < FRAME.size:
            return MediaEvent("other", 0)
        keyframe, frame_type, length, width, height, _, channel, *_, stream, time_us, _ = (
            FRAME.unpack_from(frame.body)
        )
        payload = frame.body[FRAME.size : FRAME.size + length]
        if frame_type == FRAME_END:
            return MediaEvent("end", stream)
        if channel != self.channel:
            return MediaEvent("other", stream)
        if frame_type == FRAME_VIDEO and length:
            return MediaEvent("video", stream, payload, time_us, bool(keyframe), width, height)
        if frame_type == FRAME_VIDEO_FORMAT and len(payload) >= 20:
            codec = payload[16:20].decode("ascii", "replace").upper()
            if codec in FOREIGN_CODECS:
                raise TVT9008FinalError(f"DVR records {codec}; only H264 is supported")
        elif frame_type == FRAME_AUDIO_FORMAT and len(payload) >= 16:
            tag, channels, rate, _, _, bits = WAVE.unpack_from(payload.ljust(WAVE.size, b"\0"))[:6]
            self._audio = (tag, channels, rate, bits)
        elif frame_type == FRAME_AUDIO:
            audio = self._audio_payload(audio_samples(payload))
            if audio:
                return MediaEvent("audio", stream, audio, time_us)
        return MediaEvent("other", stream, pts_us=time_us)
