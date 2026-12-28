from __future__ import annotations

import importlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "custom_components" / "tvt_archive" / "bridge"
TEMP = tempfile.TemporaryDirectory()
BASE = Path(TEMP.name)
CONFIG = BASE / "config"
STATE = BASE / "state"
CACHE = BASE / "cache"
CONFIG.mkdir()
(CONFIG / "config.json").write_text(
    json.dumps(
        {
            "server": {"bind": "127.0.0.1", "port": 18099, "token": "test-token"},
            "processing": {"encoder": "software", "max_parallel_jobs": 1},
            "cameras": [
                {
                    "id": "front_door",
                    "name": "Front Door",
                    "host": "192.0.2.10",
                    "port": 9008,
                    "username": "test",
                    "password": "not-a-real-secret",
                }
            ],
        }
    ),
    encoding="utf-8",
)
os.environ.update(
    {
        "TVT_ARCHIVE_BASE": str(ROOT),
        "CREDENTIALS_DIRECTORY": str(CONFIG),
        "STATE_DIRECTORY": str(STATE),
        "CACHE_DIRECTORY": str(CACHE),
    }
)
sys.path.insert(0, str(APP))
bridge = importlib.import_module("bridge")
native9008 = importlib.import_module("native9008")
native6036 = importlib.import_module("native6036")
sys.path.insert(0, str(ROOT / "tests"))
test_native6036 = importlib.import_module("test_native6036")


class BridgeTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls) -> None:
        bridge.EXECUTOR.shutdown(wait=False, cancel_futures=True)
        bridge.PLAYBACK_EXECUTOR.shutdown(wait=False, cancel_futures=True)
        TEMP.cleanup()

    def test_load_config_creates_file_with_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            created = bridge.load_config(path)
            self.assertGreaterEqual(len(created["server"]["token"]), 32)
            self.assertEqual(created["cameras"], [])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), created)

    def test_load_config_migrates_accelerator(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "server": {"token": "t"},
                        "processing": {"accelerator": "vaapi_full", "vaapi_driver": "iHD"},
                    }
                ),
                encoding="utf-8",
            )
            processing = bridge.load_config(path)["processing"]
            self.assertEqual(processing, {"encoder": "vaapi"})

    def test_load_config_drops_rtsp_camera_keys(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "server": {"token": "t"},
                        "cameras": [
                            {"id": "a", "archive_backend": "rtsp", "rtsp_port": 554, "channel": 2},
                            {"id": "b", "device": "dvr", "channel": 5},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                bridge.load_config(path)["cameras"],
                [{"id": "a"}, {"id": "b", "device": "dvr", "channel": 5}],
            )

    def test_authorization_requires_bearer_header(self) -> None:
        self.assertTrue(bridge.authorized("Bearer test-token"))
        self.assertFalse(bridge.authorized("Bearer wrong"))
        self.assertFalse(bridge.authorized("test-token"))
        self.assertFalse(bridge.authorized(""))

    def test_job_public_reports_real_percent(self) -> None:
        job = bridge.Job("a" * 32, "front_door", "cache", {"duration": 60})
        job.status = "running"
        job.progress = 0.437
        job.captured_seconds = 26.2
        public = job.public()
        self.assertEqual(public["progress_percent"], 44)
        self.assertEqual(public["captured_seconds"], 26.2)
        job.status = "ready"
        self.assertEqual(job.public()["progress_percent"], 100)

    def test_stop_job_marks_active_export_cancelling(self) -> None:
        job = bridge.Job("c" * 32, "front_door", "cache", {"duration": 60})
        job.status = "running"
        with patch.dict(bridge.JOBS, {job.id: job}):
            result = bridge.stop_job(job.id)
        self.assertIs(result, job)
        self.assertTrue(job.cancel_event.is_set())
        self.assertEqual(job.status, "cancelling")
        self.assertEqual(job.phase, "Cancelling")

    def test_logged_process_honors_cancel_before_start(self) -> None:
        cancel = threading.Event()
        cancel.set()
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(bridge.JobCancelled):
                bridge._run_logged_process(
                    [sys.executable, "-c", "raise SystemExit(99)"],
                    timeout=5,
                    log_path=Path(directory) / "cancel.log",
                    cancel_event=cancel,
                )

    def test_capture_span_prefers_explicit_value(self) -> None:
        self.assertEqual(bridge._captured_span_seconds({"captured_seconds": 12.5}), 12.5)
        self.assertAlmostEqual(
            bridge._captured_span_seconds(
                {
                    "first_video_time_us": 1_000_000,
                    "first_audio_time_us": 1_250_000,
                    "last_video_time_us": 4_000_000,
                    "last_audio_time_us": 3_900_000,
                }
            ),
            3.0,
        )

    def test_readable_export_filename(self) -> None:
        name = bridge.export_filename("Front Door / East", datetime(2026, 7, 30, 6, 49, 14), 16)
        self.assertEqual(
            name,
            "Front-Door-East_2026-07-30_06-49-14_to_2026-07-30_06-49-30.mp4",
        )

    def test_archive_paths_reject_path_components(self) -> None:
        self.assertEqual(
            bridge.camera_index_directory("front_door").resolve(),
            (bridge.INDEX / "front_door").resolve(),
        )
        with self.assertRaises(ValueError):
            bridge.camera_index_directory("../outside")
        for value in ("../escape", "nested/name", r"nested\name", ".", ""):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    bridge.validated_cache_name(value)

    @unittest.skipIf(os.name == "nt", "POSIX symlink semantics")
    def test_archive_paths_reject_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            link = bridge.INDEX / "escape-link"
            link.unlink(missing_ok=True)
            link.symlink_to(outside, target_is_directory=True)
            try:
                with self.assertRaises(ValueError):
                    bridge.path_under(bridge.INDEX, "escape-link", "file.json")
            finally:
                link.unlink(missing_ok=True)

    def test_low_quality_uses_software_x264_by_default(self) -> None:
        pre, out = bridge.video_args("low", "software")
        self.assertEqual(pre, [])
        self.assertIn("libx264", out)
        self.assertIn("scale=854:480:flags=fast_bilinear", out)

    def test_vaapi_encoder_uses_full_gpu_pipeline(self) -> None:
        pre, out = bridge.video_args("low", "vaapi")
        joined = " ".join(pre + out)
        self.assertIn("-hwaccel_output_format vaapi", joined)
        self.assertIn("scale_vaapi=w=854:h=480:format=nv12", joined)
        self.assertIn("-c:v h264_vaapi", joined)

    def test_copy_mode_never_encodes(self) -> None:
        self.assertEqual(bridge.video_args("original", "copy"), ([], ["-c:v", "copy"]))

    def test_playback_copies_only_with_short_learned_gop(self) -> None:
        capability = bridge._camera_capabilities_path("front_door")
        capability.unlink(missing_ok=True)
        self.assertEqual(bridge.playback_video_mode("front_door"), bridge.ENCODER)
        bridge._remember_capability("front_door", "gop_seconds", 2.0)
        self.assertEqual(bridge.playback_video_mode("front_door"), "copy")
        bridge._remember_capability("front_door", "gop_seconds", 8.0)
        self.assertEqual(bridge.playback_video_mode("front_door"), bridge.ENCODER)

    def test_metadata_and_media_locks_are_independent(self) -> None:
        self.assertIsNot(
            bridge.camera_session_slot("front_door"), bridge.metadata_lock("front_door")
        )

    def test_one_camera_session_at_a_time_by_default(self) -> None:
        slot = bridge.camera_session_slot("front_door")
        self.assertEqual(bridge.NATIVE_SESSION_LIMIT, 1)
        self.assertTrue(slot.acquire(blocking=False))
        try:
            self.assertFalse(slot.acquire(blocking=False))
        finally:
            slot.release()

    def test_rejected_login_is_not_retried_at_once(self) -> None:
        attempts = []

        def reject(client):
            attempts.append(client.password)
            raise native9008.TVT9008AuthError("Camera rejected the login (code 2)")

        item = {"host": "192.0.2.10", "port": 9008, "username": "u", "password": "bad"}
        with patch.object(native9008.TVT9008Client, "connect", reject):
            for _ in range(3):
                with self.assertRaises(native9008.TVT9008AuthError):
                    bridge._metadata_client(item).connect()
            with self.assertRaises(native9008.TVT9008AuthError):
                bridge._metadata_client({**item, "password": "new"}).connect()
        self.assertEqual(attempts, ["bad", "new"])
        bridge.AUTH_FAILURES.clear()

    def test_camera_connection_is_reused_until_it_breaks(self) -> None:
        self.addCleanup(bridge.SHARED_CLIENTS.clear)
        with patch.object(bridge, "_metadata_client") as client:
            client.return_value.timed_out = False
            client.return_value.sock.getsockopt.return_value = b"\x01"
            for _ in range(3):
                with bridge.camera_client("front_door") as used:
                    used.sd_card()
            self.assertEqual(client.call_count, 1)
            with self.assertRaises(EOFError), bridge.camera_client("front_door"):
                raise EOFError
            client.return_value.close.assert_called_once()
            with bridge.camera_client("front_door") as used:
                used.timed_out = True
            with bridge.camera_client("front_door"):
                pass
            self.assertEqual(client.call_count, 3)
            bridge.SHARED_CLIENTS["front_door"].used -= bridge.SHARED_IDLE_SECONDS + 1
            bridge.close_idle_clients()
            self.assertIsNone(bridge.SHARED_CLIENTS["front_door"].client)

    def test_stalled_camera_is_reported(self) -> None:
        self.addCleanup(bridge.STALLS.clear)
        item = bridge.camera("front_door")

        def stall(client):
            raise native9008.TVT9008LoginStalled("Camera did not answer the login")

        with patch.object(native9008.TVT9008Client, "connect", stall):
            for _ in range(2):
                with self.assertRaises(TimeoutError):
                    bridge._metadata_client(item).connect()
        status = bridge._stall_status("front_door")
        self.assertIn("restart it", status["error"])
        self.assertEqual(set(status["login_stalled"]), {"since"})
        with patch.object(native9008.TVT9008Client, "connect"):
            bridge._metadata_client(item).connect()
        self.assertEqual(bridge._stall_status("front_door"), {})

    def test_status_rechecks_a_stall_seen_by_another_connection(self) -> None:
        self.addCleanup(bridge.STALLS.clear)
        item = bridge.camera("front_door")
        stalled = native9008.TVT9008LoginStalled("Camera did not answer the login")
        with patch.object(native9008.TVT9008Client, "connect", side_effect=stalled):
            with self.assertRaises(TimeoutError):
                bridge._metadata_client(item).connect()
            bridge._recheck_stall("front_door")
        self.assertIn("login_stalled", bridge._stall_status("front_door"))
        with (
            patch.object(native9008.TVT9008Client, "connect") as connect,
            patch.object(bridge, "_camera_in_use", return_value=True),
        ):
            bridge._recheck_stall("front_door")
        connect.assert_not_called()
        self.assertIn("login_stalled", bridge._stall_status("front_door"))
        with patch.object(native9008.TVT9008Client, "connect"):
            bridge._recheck_stall("front_door")
        self.assertEqual(bridge._stall_status("front_door"), {})
        with patch.object(native9008.TVT9008Client, "connect") as connect:
            bridge._recheck_stall("front_door")
        connect.assert_not_called()

    def test_dvr_camera_definition(self) -> None:
        item = bridge.normalize_camera_definition(
            {
                "name": "Garage DVR",
                "host": "192.0.2.20",
                "username": "admin",
                "password": "pw",
                "device": "dvr",
                "channel": 3,
            }
        )
        self.assertEqual((item["device"], item["port"], item["channel"]), ("dvr", 6036, 3))
        client = bridge._metadata_client(item)
        self.assertIsInstance(client, native6036.TVT6036Client)
        self.assertEqual((client.port, client.channel), (6036, 2))
        env = bridge.capture_environment(item, None)
        self.assertEqual(
            (env["TVT_DEVICE"], env["TVT_CHANNEL"], env["TVT_PORT"]), ("dvr", "2", "6036")
        )
        ipc = bridge.normalize_camera_definition({**item, "device": "ipc", "port": None})
        self.assertNotIn("device", ipc)
        self.assertEqual(ipc["port"], 9008)
        with self.assertRaises(ValueError):
            bridge.normalize_camera_definition({**item, "channel": 0})
        with self.assertRaises(ValueError):
            bridge.normalize_camera_definition({**item, "device": "nvr"})

    def test_dvr_connection_test(self) -> None:
        dvr = test_native6036.FakeDVR()
        dvr.start()
        self.addCleanup(dvr.done.set)
        self.addCleanup(dvr.server.close)
        item = bridge.normalize_camera_definition(
            {
                "name": "Garage DVR",
                "host": "127.0.0.1",
                "port": dvr.port,
                "username": "admin",
                "password": "secret",
                "device": "dvr",
                "channel": 3,
            }
        )
        result = bridge.test_camera_definition(item)
        self.assertEqual(result["channels"], 4)
        self.assertEqual(result["model"], "TD-2708")
        self.assertEqual(result["recording_dates"], 1)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg")
    def test_dvr_live_snapshot(self) -> None:
        h264 = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x240:rate=25",
                "-frames:v",
                "1",
                "-c:v",
                "libx264",
                "-f",
                "h264",
                "-",
            ],
            capture_output=True,
            check=True,
        ).stdout
        dvr = test_native6036.FakeDVR(live=[b"\x00\x00\x00\x01\x41" + bytes(20), h264])
        dvr.start()
        self.addCleanup(dvr.done.set)
        self.addCleanup(dvr.server.close)
        item = bridge.normalize_camera_definition(
            {
                "id": "garage",
                "name": "Garage",
                "host": "127.0.0.1",
                "port": dvr.port,
                "username": "admin",
                "password": "secret",
                "device": "dvr",
                "channel": 3,
            }
        )
        self.addCleanup(bridge.SNAPSHOTS.clear)
        with patch.dict(bridge.CAMERAS, {"garage": item}):
            image = bridge.live_snapshot("garage")
            self.assertIs(bridge.live_snapshot("garage"), image)
            with self.assertRaisesRegex(ValueError, "DVR channel"):
                bridge.live_client("front_door")
        self.assertTrue(image.startswith(b"\xff\xd8"))
        time.sleep(0.1)
        kinds = [kind for kind, *_ in dvr.requests]
        self.assertEqual(kinds[1:5], [0x201, 0x50C, 0x204, 0x102])

    def dvr_channels(self, dvr, count: int = 4) -> None:
        dvr.start()
        self.addCleanup(dvr.done.set)
        self.addCleanup(dvr.server.close)
        self.addCleanup(lambda: [shared.drop() for shared in bridge.SHARED_CLIENTS.values()])
        self.addCleanup(bridge.SHARED_CLIENTS.clear)
        items = {
            f"ch{number}": bridge.normalize_camera_definition(
                {
                    "id": f"ch{number}",
                    "name": f"Channel {number}",
                    "host": "127.0.0.1",
                    "port": dvr.port,
                    "username": "admin",
                    "password": "secret",
                    "device": "dvr",
                    "channel": number,
                }
            )
            for number in range(1, count + 1)
        }
        for target, value in (
            (bridge.CAMERAS, items),
            (bridge.CAMERA_SESSION_SLOTS, {key: threading.BoundedSemaphore(1) for key in items}),
            (bridge.METADATA_LOCKS, {key: threading.Lock() for key in items}),
            (bridge.CAMERA_LOCKS, {key: threading.Lock() for key in items}),
        ):
            patcher = patch.dict(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @unittest.skipUnless(hasattr(socket, "TCP_INFO"), "TCP_INFO")
    def test_dead_connection_with_unread_data_is_noticed(self) -> None:
        for reset in (False, True):
            with self.subTest(reset=reset), socket.create_server(("127.0.0.1", 0)) as server:
                sock = socket.create_connection(server.getsockname())
                self.addCleanup(sock.close)
                peer, _ = server.accept()
                peer.sendall(b"1111\x00\x00\x00\x00")
                client = MagicMock(sock=sock)
                self.assertTrue(bridge._connected(client))
                if reset:
                    peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                peer.close()
                time.sleep(0.05)
                self.assertFalse(bridge._connected(client))

    def test_dvr_channels_share_one_connection(self) -> None:
        dvr = test_native6036.FakeDVR(channels=16)
        self.dvr_channels(dvr, 16)
        now = test_native6036.START.replace(hour=11)
        with (
            patch.object(bridge, "camera_now", return_value=now),
            patch.object(bridge, "camera_rule", return_value=None),
        ):
            for _ in range(3):
                for number in range(1, 17):
                    status = bridge.get_status(f"ch{number}")
                    self.assertTrue(status["online"])
                    self.assertEqual(status["timeline_today"]["recorded_hours"], 0.17)
                    self.assertEqual(status["sd_card"]["status"], "unknown")
        self.assertEqual(dvr.connections, 1)
        masks = [
            test_native6036.native6036.COMMAND.unpack(body)[2]
            for kind, _, _, body in dvr.requests
            if kind == 0x501
        ]
        self.assertEqual(set(masks), {1 << channel for channel in range(16)})
        self.assertEqual(len(masks), 32)
        self.assertLessEqual(set(dvr.kinds()), dvr.ALLOWED)

    def test_dvr_channel_change_is_checked(self) -> None:
        dvr = test_native6036.FakeDVR(channels=4)
        self.dvr_channels(dvr, 2)
        lost = dict(bridge.CAMERAS["ch2"])
        lost.pop("channel")
        with patch.dict(bridge.CAMERAS, {"ch2": lost}), patch.object(bridge, "persist_camera_map"):
            self.assertNotIn("channel", bridge.safe_camera("ch2"))
            bridge.update_camera_definition("ch2", {"channel": 4})
            saved = bridge.persist_camera_map.call_args.args[0]
            self.assertEqual(saved["ch2"]["channel"], 4)
            with self.assertRaisesRegex(native9008.TVT9008Error, "4 channels"):
                bridge.update_camera_definition("ch2", {"channel": 5})

    def test_dvr_channels_share_one_playback_slot(self) -> None:
        self.dvr_channels(test_native6036.FakeDVR())
        self.assertIs(bridge.camera_session_slot("ch1"), bridge.camera_session_slot("ch2"))
        self.assertIsNot(
            bridge.camera_session_slot("ch1"), bridge.camera_session_slot("front_door")
        )
        session = bridge.FrameSession(id="7" * 32, camera_id="ch2", request={})
        with patch.dict(bridge.FRAME_SESSIONS, {session.id: session}):
            self.assertTrue(bridge._camera_in_use("ch1"))
            self.assertFalse(bridge._camera_in_use("front_door"))
            self.assertEqual(bridge._viewer_seen("ch3"), session.last_access)
            bridge._stop_viewers("front_door")
            self.assertFalse(session.stop_event.is_set())
            bridge._stop_viewers("ch4")
            self.assertTrue(session.stop_event.is_set())
        self.assertFalse(bridge._camera_in_use("ch1"))

    def test_dvr_stream_plays_to_the_end(self) -> None:
        dvr = test_native6036.FakeDVR(ranges=((0, 21),))
        dvr.start()
        self.addCleanup(dvr.done.set)
        self.addCleanup(dvr.server.close)
        item = bridge.normalize_camera_definition(
            {
                "id": "garage",
                "name": "Garage",
                "host": "127.0.0.1",
                "port": dvr.port,
                "username": "admin",
                "password": "secret",
                "device": "dvr",
                "channel": 3,
            }
        )
        start = test_native6036.START
        session = bridge.FrameSession(
            id="9" * 32,
            camera_id="garage",
            request={"start": start.isoformat(), "duration": 60, "quality": "original"},
        )
        with (
            patch.dict(bridge.CAMERAS, {"garage": item}),
            patch.dict(bridge.CAMERA_SESSION_SLOTS, {"garage": threading.BoundedSemaphore(1)}),
            patch.object(bridge, "camera_zone", return_value=None),
            patch.object(bridge, "should_release_bag", return_value=True),
        ):
            bridge.run_frame_session(session)
        kinds = [kind for kind, _ in session.queue]
        self.assertEqual(session.status, "complete")
        self.assertEqual(kinds.count(bridge.REC_VIDEO), 21 * 25)
        self.assertGreater(kinds.count(bridge.REC_AUDIO), 0)
        self.assertEqual(kinds[-1], bridge.REC_END)
        self.assertEqual((session.width, session.height), (704, 576))
        self.assertLessEqual(set(dvr.kinds()), dvr.ALLOWED)
        self.assertEqual(session.bags, 5)

    def test_reentered_login_is_tested_again(self) -> None:
        item = bridge.camera("front_door")
        bridge.AUTH_FAILURES[bridge._guard_key(item)] = time.time()
        with (
            patch.object(bridge, "test_camera_definition", return_value={"online": True}) as test,
            patch.object(bridge, "persist_camera_map"),
        ):
            bridge.update_camera_definition("front_door", {"password": item["password"]})
        test.assert_called_once()
        self.assertNotIn(bridge._guard_key(item), bridge.AUTH_FAILURES)

    def test_thumbnails_yield_to_viewers(self) -> None:
        start = datetime(2026, 9, 5, 8, 0)
        bridge.CLOCKS["front_door"] = (float("inf"), None)
        self.addCleanup(bridge.CLOCKS.clear)
        with (
            patch.object(bridge, "_metadata_client") as client,
            patch.object(bridge, "THUMBNAIL_WAIT_SECONDS", 0.3),
        ):
            bridge.hold_thumbnails()
            self.addCleanup(setattr, bridge, "thumbnail_hold_until", 0.0)
            with self.assertRaises(bridge.ThumbnailBusy):
                bridge.get_thumbnail("front_door", start)
            bridge.thumbnail_hold_until = 0.0
            stream = bridge.FrameSession(id="f" * 32, camera_id="front_door", request={})
            stream.status = "playing"
            with bridge.SESSIONS_LOCK:
                bridge.FRAME_SESSIONS[stream.id] = stream
            try:
                with self.assertRaises(bridge.ThumbnailBusy):
                    bridge.get_thumbnail("front_door", start)
            finally:
                with bridge.SESSIONS_LOCK:
                    bridge.FRAME_SESSIONS.pop(stream.id, None)
        client.assert_not_called()

    def test_thumbnails_wait_out_a_hold_but_not_a_live_viewer(self) -> None:
        self.addCleanup(setattr, bridge, "thumbnail_hold_until", 0.0)
        bridge.hold_thumbnails()
        give_up = bridge._yield_to_viewers("front_door")
        released = threading.Timer(0.3, bridge.hold_thumbnails, args=(0,))
        released.start()
        began = time.monotonic()
        bridge._wait_for_camera("front_door", give_up)
        self.assertLess(time.monotonic() - began, 2)
        stream = bridge.FrameSession(id="e" * 32, camera_id="front_door", request={})
        stream.status = "playing"
        with bridge.SESSIONS_LOCK:
            bridge.FRAME_SESSIONS[stream.id] = stream
        try:
            give_up = bridge._yield_to_viewers("front_door")
            self.assertFalse(give_up())
            stream.last_access += 1
            began = time.monotonic()
            with self.assertRaises(bridge.ThumbnailBusy):
                bridge._wait_for_camera("front_door", give_up)
            self.assertLess(time.monotonic() - began, 1)
        finally:
            with bridge.SESSIONS_LOCK:
                bridge.FRAME_SESSIONS.pop(stream.id, None)

    def test_thumbnail_cache_follows_the_camera_zone(self) -> None:
        start = datetime(2026, 11, 8, 23, 52, 12)
        epoch = int(datetime(2026, 11, 8, 21, 52, 12, tzinfo=UTC).timestamp())
        bridge.THUMBS.mkdir(parents=True, exist_ok=True)
        cached = bridge.THUMBS / f"front_door-{epoch}.jpg"
        cached.write_bytes(b"jpeg")
        self.addCleanup(cached.unlink)
        self.addCleanup(bridge.CLOCKS.clear)
        self.addCleanup(setattr, bridge, "thumbnail_hold_until", 0.0)
        bridge.CLOCKS["front_door"] = (float("inf"), "EET-2")
        with (
            patch.object(bridge, "_metadata_client") as client,
            patch.object(bridge, "THUMBNAIL_WAIT_SECONDS", 0.3),
        ):
            self.assertEqual(bridge.get_thumbnail("front_door", start), cached)
            bridge.CLOCKS["front_door"] = (float("inf"), "UTC0")
            bridge.hold_thumbnails()
            with self.assertRaises(bridge.ThumbnailBusy):
                bridge.get_thumbnail("front_door", start)
        client.assert_not_called()

    def test_sd_card_is_never_read_while_recording(self) -> None:
        self.addCleanup(bridge.SD_CARD_IDLE.clear)
        self.addCleanup(bridge.SD_CARD_DUE.clear)
        self.addCleanup(bridge.SD_CARD_LISTED.clear)
        self.addCleanup(bridge.RECORDER_RETRY.clear)
        path = bridge._camera_capabilities_path("front_door")
        self.addCleanup(path.unlink, missing_ok=True)
        client = MagicMock()
        client.sd_card.return_value = {"status": "normal", "total_gb": 116.0, "used_gb": 90.1}
        clock = [1000.0]

        def poll(recording: bool, card: bool = True, step: float = 120.0) -> dict:
            clock[0] += step
            client.recorder.return_value = {"recording": recording, "card": card}
            return bridge._sd_card("front_door", client)

        with patch.object(bridge.time, "monotonic", side_effect=lambda: clock[0]):
            for _ in range(2000):
                state = poll(True)
            self.assertEqual(state, {"status": "normal", "total_gb": None, "used_gb": None})
            for recording in (False, True, False, False, True):
                self.assertEqual(poll(recording)["status"], "normal")
            client.sd_card.assert_not_called()
            for _ in range(600):
                poll(False)
            client.sd_card.assert_called_once()
            self.assertEqual(poll(True)["total_gb"], 116.0)
            client.sd_card.return_value = {
                "status": "no_sd_card",
                "total_gb": None,
                "used_gb": None,
            }
            self.assertEqual(poll(False, card=False)["status"], "no_sd_card")
            self.assertEqual(poll(False, card=False)["status"], "no_sd_card")
            client.recorder.return_value = None
            client.sd_card.reset_mock()
            self.assertEqual(bridge._sd_card("front_door", client)["status"], "unknown")
            client.sd_card.assert_not_called()
            client.recorder.reset_mock()
            client.recorder.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                bridge._sd_card("front_door", client)
            for _ in range(20):
                self.assertEqual(bridge._sd_card("front_door", client)["status"], "unknown")
            client.recorder.assert_called_once()
            client.recorder.side_effect = None
            bridge.SD_CARD_LISTED.clear()
            bridge.SD_CARD_DUE.clear()
            clock[0] += bridge.RECORDER_RETRY_SECONDS
            client.sd_card.return_value = {"status": "normal", "total_gb": 116.0, "used_gb": 90.1}
            for _ in range(600):
                self.assertEqual(poll(False, card=False)["status"], "normal")
            client.sd_card.assert_called_once()

    def test_availability_searches_only_the_ends_again(self) -> None:
        now = datetime(2026, 12, 28, 11, 30)
        archive = [("2026-12-25T06:32:32", "2026-12-28T11:29:00", "schedule")]
        searches = []

        def search(camera_id, start, stop, *, cache_name, ttl):
            searches.append((cache_name, ttl))
            segments = [
                {"start": a, "stop": b, "type": kind}
                for a, b, kind in (full if cache_name.startswith("history") and ttl else archive)
                if a < stop.isoformat() and b > start.isoformat()
            ]
            return {"raw_segments": segments, **bridge.merge_segments(segments, start, stop)}

        full = [("2026-12-24T01:00:00", "2026-12-28T00:00:10", "schedule")]
        with (
            patch.object(bridge, "camera_now", return_value=now),
            patch.object(bridge, "search_window", side_effect=search),
        ):
            result = bridge.get_availability("front_door", 45)
            self.assertEqual(result["earliest"], "2026-12-25T06:32:32")
            self.assertEqual(result["latest"], "2026-12-28T11:29:00")
            self.assertEqual(
                result["days_with_recordings"],
                ["2026-12-25", "2026-12-26", "2026-12-27", "2026-12-28"],
            )
            self.assertEqual(
                searches,
                [
                    ("history-45", 41400),
                    ("day-2026-12-28", 60),
                    ("day-2026-12-24", 1800),
                    ("day-2026-12-25", 1800),
                ],
            )
            archive[:] = [("2026-12-28T10:00:00", "2026-12-28T11:29:00", "schedule")]
            searches.clear()
            result = bridge.get_availability("front_door", 45)
            self.assertEqual(result["earliest"], "2026-12-28T10:00:00")
            self.assertEqual(result["days_with_recordings"], ["2026-12-28"])
            self.assertEqual(searches[-1], ("history-45", 0))
            archive.clear()
            full.clear()
            result = bridge.get_availability("front_door", 45)
            self.assertIsNone(result["earliest"])
            self.assertEqual(result["available_history_hours"], 0)

    def test_wifi_is_read_rarely_and_never_during_playback(self) -> None:
        self.addCleanup(bridge.WIFI_READINGS.clear)
        self.addCleanup(setattr, bridge, "thumbnail_hold_until", 0.0)
        client = MagicMock()
        client.wifi.return_value = {"quality": 84}
        bridge.hold_thumbnails()
        self.assertIsNone(bridge._wifi("front_door", client))
        client.wifi.assert_not_called()
        bridge.thumbnail_hold_until = 0.0
        self.assertEqual(bridge._wifi("front_door", client), {"quality": 84})
        client.wifi.return_value = {"quality": 10}
        self.assertEqual(bridge._wifi("front_door", client), {"quality": 84})
        client.wifi.assert_called_once()
        now = time.monotonic()
        with patch.object(bridge.time, "monotonic", return_value=now + 3601):
            self.assertEqual(bridge._wifi("front_door", client), {"quality": 10})
        client.wifi.side_effect = OSError
        with patch.object(bridge.time, "monotonic", return_value=now + 7300):
            self.assertEqual(bridge._wifi("front_door", client), {"quality": 10})

    def test_queued_hls_session_can_be_cancelled(self) -> None:
        session = bridge.PlaybackSession(
            id="c" * 32,
            camera_id="front_door",
            request={"start": "2026-09-05T08:00:00", "duration": 60},
            work_directory=str(bridge.WORK / "cancelled"),
        )
        session.stop_event.set()
        slot = bridge.camera_session_slot("front_door")
        slot.acquire()
        try:
            bridge.generate_hls_session(session)
        finally:
            slot.release()
        self.assertEqual(session.status, "stopped")

    def test_newest_viewer_stops_older_playback(self) -> None:
        old_stream = bridge.FrameSession(id="d" * 32, camera_id="front_door", request={})
        old_stream.status = "playing"
        old_hls = bridge.PlaybackSession(
            id="e" * 32, camera_id="front_door", request={}, work_directory=str(bridge.WORK)
        )
        old_hls.status = "running"
        with bridge.SESSIONS_LOCK:
            bridge.FRAME_SESSIONS[old_stream.id] = old_stream
            bridge.SESSIONS[old_hls.id] = old_hls
        try:
            with patch.object(bridge, "NATIVE_SESSION_LIMIT", 2):
                bridge._stop_viewers("front_door")
                self.assertTrue(old_stream.stop_event.is_set())
                self.assertFalse(old_hls.stop_event.is_set())
                self.assertEqual(old_stream.stop_reason, "Camera in use")
                old_stream.status = "stopped"
                bridge._stop_viewers("front_door")
                self.assertFalse(old_hls.stop_event.is_set())
            bridge._stop_viewers("front_door")
            self.assertTrue(old_hls.stop_event.is_set())
        finally:
            with bridge.SESSIONS_LOCK:
                bridge.FRAME_SESSIONS.pop(old_stream.id, None)
                bridge.SESSIONS.pop(old_hls.id, None)

    def test_events_come_from_non_continuous_segments(self) -> None:
        day = datetime(2026, 9, 5)
        result = bridge.merge_segments(
            [
                {"start": "2026-09-05T00:00:00", "stop": "2026-09-05T12:00:00", "type": "schedule"},
                {"start": "2026-09-05T08:00:00", "stop": "2026-09-05T08:00:30", "type": "motion"},
                {"start": "2026-09-04T23:59:50", "stop": "2026-09-05T00:00:20", "type": "sensor"},
            ],
            day,
            day.replace(hour=23, minute=59, second=59),
        )
        self.assertEqual(
            result["events"],
            [
                {"start": "2026-09-05T00:00:00", "stop": "2026-09-05T00:00:20", "type": "sensor"},
                {"start": "2026-09-05T08:00:00", "stop": "2026-09-05T08:00:30", "type": "motion"},
            ],
        )
        self.assertEqual(len(result["merged_ranges"]), 1)

    def test_frame_record_round_trip(self) -> None:
        record = bridge.frame_record(bridge.REC_VIDEO, bridge.KEYFRAME_FLAG, 1234567, b"abc")
        magic, kind, flags, pts, length = bridge.FRAME_HEADER.unpack_from(record)
        self.assertEqual((magic, kind, flags, pts, length), (b"TF", 1, 1, 1234567, 3))
        self.assertEqual(record[bridge.FRAME_HEADER.size :], b"abc")

    def test_next_bag_waits_for_the_viewer(self) -> None:
        self.assertTrue(bridge.should_release_bag(True, 100, 0, True))
        self.assertFalse(bridge.should_release_bag(True, 250, 0, True))
        self.assertTrue(bridge.should_release_bag(True, 250, 120, True))
        self.assertFalse(bridge.should_release_bag(True, 100, 0, False))
        self.assertFalse(bridge.should_release_bag(False, 0, 0, True))

    def test_access_units_split_on_aud(self) -> None:
        aud = b"\x00\x00\x00\x01\x09\xf0"
        idr = b"\x00\x00\x00\x01\x65\x88"
        p_frame = b"\x00\x00\x01\x41\x9a"
        stream = bytearray(aud + idr + aud + p_frame + aud + p_frame[:3])
        units = bridge.split_access_units(stream)
        self.assertEqual(units, [aud + idr, aud + p_frame])
        self.assertEqual(bytes(stream), aud + p_frame[:3])
        self.assertTrue(bridge.access_unit_is_keyframe(units[0]))
        self.assertFalse(bridge.access_unit_is_keyframe(units[1]))

    def test_quiet_stream_notices_a_closed_viewer(self) -> None:
        stream = bridge.FrameSession(id="e" * 32, camera_id="front_door", request={})
        stream.status = "playing"
        with bridge.SESSIONS_LOCK:
            bridge.FRAME_SESSIONS[stream.id] = stream
        self.addCleanup(bridge.FRAME_SESSIONS.pop, stream.id, None)
        written: list[bytes] = []

        class Closed:
            def write(self, data: bytes) -> None:
                written.append(data)
                if len(written) > 1:
                    raise BrokenPipeError

            def flush(self) -> None:
                pass

        handler = object.__new__(bridge.Handler)
        handler.wfile = Closed()
        handler.send_response = handler.send_header = lambda *args: None
        handler.end_headers = handler._headers = lambda: None
        with patch.object(bridge, "STREAM_PING_SECONDS", 0):
            handler._serve_frames(stream.id)
        self.assertEqual(written[0], bridge.frame_record(bridge.REC_IDLE, 0, 0))
        self.assertEqual(stream.readers, 0)
        self.assertGreater(stream.reader_left, 0)

    def test_frame_stream_counts_as_camera_use(self) -> None:
        stream = bridge.FrameSession(id="a" * 32, camera_id="front_door", request={})
        with bridge.SESSIONS_LOCK:
            bridge.FRAME_SESSIONS[stream.id] = stream
        try:
            self.assertTrue(bridge.camera_has_active_jobs("front_door"))
            with self.assertRaises(ValueError):
                bridge.delete_camera_definition("front_door")
            stream.status = "stopped"
            self.assertFalse(bridge.camera_has_active_jobs("front_door"))
        finally:
            with bridge.SESSIONS_LOCK:
                bridge.FRAME_SESSIONS.pop(stream.id, None)

    def test_seek_stops_the_old_stream_first(self) -> None:
        sent: list[tuple[int, int]] = []

        class Client(native9008.TVT9008Client):
            def __init__(self):
                super().__init__("camera", 9008, "user", "password")

            def send(self, kind, request_id, body=b""):
                sent.append((kind, request_id))

        stream = bridge.FrameSession(id="b" * 32, camera_id="front_door", request={})
        stream.client = Client()
        for minute in (1, 2):
            stream.seek_to = datetime(2026, 9, 5, 2, minute)
            bridge._begin_seek(stream)
        stop, start = native9008.KIND_PLAYBACK_STOP, native9008.KIND_PLAYBACK_START
        self.assertEqual(sent, [(stop, 0), (start, 12), (stop, 0), (start, 13)])
        self.assertEqual(stream.pending_target, datetime(2026, 9, 5, 2, 2))

    def test_stalled_seek_gives_up_after_reconnecting(self) -> None:
        stream = bridge.FrameSession(id="c" * 32, camera_id="front_door", request={})
        stream.pending_target = datetime(2026, 9, 5, 2, 0)
        stream.seek_reconnects = bridge.STREAM_SEEK_RECONNECTS
        with self.assertRaises(TimeoutError):
            bridge._reconnect_seek(stream)

    def test_seek_reconnect_stops_the_old_playback_first(self) -> None:
        stream = bridge.FrameSession(id="d" * 32, camera_id="front_door", request={})
        stream.pending_target = datetime(2026, 9, 5, 2, 0)
        old = MagicMock()
        stream.client = old
        with (
            patch.object(bridge, "_metadata_client") as client,
            patch.object(bridge, "_drain"),
        ):
            bridge._reconnect_seek(stream)
        self.assertEqual([call[0] for call in old.method_calls], ["stop_playback", "close"])
        self.assertIs(stream.client, client.return_value)
        client.return_value.connect.assert_called_once()

    def test_utc_offset_follows_the_timestamp(self) -> None:
        for month in (1, 7):
            stamp = int(datetime(2026, month, 15, 12).timestamp() * 1_000_000)
            expected = datetime.fromtimestamp(stamp / 1_000_000).astimezone().utcoffset()
            self.assertEqual(bridge.utc_offset_at(stamp, None), int(expected.total_seconds()))
        cairo = native9008.posix_zone("EET-2DST-3:00,M4.5.5/0,M10.5.5/0")
        for month, offset in ((1, 7200), (7, 10800)):
            stamp = int(datetime(2026, month, 15, 12, tzinfo=UTC).timestamp() * 1_000_000)
            self.assertEqual(bridge.utc_offset_at(stamp, cairo), offset)

    def test_camera_times_use_the_camera_zone(self) -> None:
        zone = native9008.posix_zone("EET-2")
        start, stop = bridge._epochs(datetime(2026, 11, 8, 23, 52, 12), datetime(2026, 11, 9), zone)
        self.assertEqual(start, int(datetime(2026, 11, 8, 21, 52, 12, tzinfo=UTC).timestamp()))
        self.assertEqual(stop - start, 468)
        self.addCleanup(bridge.CLOCKS.clear)
        self.addCleanup(bridge.SHARED_CLIENTS.clear)
        with patch.object(bridge, "_metadata_client") as client:
            client.return_value.timed_out = False
            client.return_value.sock.getsockopt.return_value = b"\x01"
            client.return_value.clock_rule.return_value = "EET-2"
            self.assertEqual(bridge.camera_rule("front_door"), "EET-2")
            self.assertEqual(bridge.camera_rule("front_door"), "EET-2")
            client.return_value.clock_rule.side_effect = TimeoutError
            bridge.CLOCKS["front_door"] = (0.0, "EET-2")
            self.assertEqual(bridge.camera_rule("front_door"), "EET-2")
        self.assertEqual(client.call_count, 1)
        env = bridge.capture_environment(bridge.camera("front_door"), "EET-2")
        self.assertEqual(env["TZ"], "EET-2")

    def test_importing_the_bridge_does_not_drop_privileges(self) -> None:
        probe = (
            "import os, sys\n"
            "def boom(*_): raise SystemExit('privileges touched at import')\n"
            "os.geteuid = lambda: 0\n"
            "for name in ('setuid', 'setgid', 'setgroups', 'chown'): setattr(os, name, boom)\n"
            f"sys.path.insert(0, {str(Path(bridge.__file__).parent)!r})\n"
            "import bridge\n"
            "print('imported')\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True, env=os.environ.copy()
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("imported", completed.stdout)

    def test_stream_request_is_validated(self) -> None:
        with self.assertRaises(ValueError):
            bridge.create_frame_session("front_door", {"start": "not a time"})
        with self.assertRaises(ValueError):
            bridge.create_frame_session(
                "front_door", {"start": "2026-09-05T02:00:00", "quality": "4k"}
            )
        with self.assertRaises(KeyError):
            bridge.create_frame_session("nope", {"start": "2026-09-05T02:00:00"})

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_completed_export_cross_device_fallback_is_atomic(self) -> None:
        source = bridge.WORK / "cross-device-source.mp4"
        destination = bridge.CACHE / "cross-device-destination.mp4"
        payload = b"test-export" * 1024
        source.write_bytes(payload)
        destination.unlink(missing_ok=True)
        real_replace = bridge.os.replace
        calls = {"count": 0}

        def replace_with_exdev_once(src, dst):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError(18, "Invalid cross-device link")
            return real_replace(src, dst)

        with patch.object(bridge.os, "replace", side_effect=replace_with_exdev_once):
            bridge.promote_completed_file(source, destination)

        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), payload)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(calls["count"], 2)
        destination.unlink(missing_ok=True)

    def test_video_follows_the_cameras_clock_evenly(self) -> None:
        jitter = [0, 13_000, -11_000, 7_000, -5_000, 15_000, -15_000, 3_000]
        stamps = [i * 40_000 + jitter[i % len(jitter)] for i in range(400)]
        pts = self._fed_pts(stamps, 27.25)
        steps = [b - a for a, b in zip(pts[100:-1], pts[101:], strict=True)]
        self.assertLess(max(abs(step - 3600) for step in steps), 90)
        self.assertLess(abs(pts[-1] - (stamps[-1] - stamps[0]) * 9 / 100), 1800)

    def test_frame_clock_keeps_recording_time(self) -> None:
        jitter = [0, 13_000, -11_000, 7_000, -5_000, 15_000, -15_000, 3_000]
        stamps = [1_790_000_000_000_000 + i * 40_000 + jitter[i % 8] for i in range(300)]
        clock = bridge.FrameClock()
        times = [clock.time(stamp) for stamp in stamps]
        self.assertEqual(times[0], stamps[0])
        self.assertTrue(clock.follows(stamps[-1] + 40_000))
        self.assertFalse(clock.follows(stamps[-1] + 3_000_000))
        self.assertLess(
            max(abs(b - a - 40_000) for a, b in zip(times[100:-1], times[101:], strict=True)), 1000
        )
        self.assertLess(abs(times[-1] - stamps[-1]), 20_000)

    def test_panel_audio_plays_back_to_back(self) -> None:
        jitter = [0, 13_000, -11_000, 7_000, -5_000, 15_000, -15_000, 3_000]
        base = 1_790_000_000_000_000
        stamps = [base + i * 40_000 + jitter[i % 8] for i in range(1, 400)]
        session = bridge.FrameSession("s", "c", {})
        times = [bridge._audio_time(session, stamp, 40_000) for stamp in [base + 74_000, *stamps]]
        steps = [b - a for a, b in zip(times, times[1:], strict=False)]
        self.assertEqual(sum(step != 40_000 for step in steps), 1)
        self.assertLess(abs(times[-1] - base - 399 * 40_000), 5_000)
        later = bridge._audio_time(session, times[-1] + 9_000_000, 40_000)
        self.assertEqual(later, times[-1] + 9_000_000)

    def test_recording_gaps_are_closed(self) -> None:
        stamps = [i * 40_000 for i in range(60)]
        stamps += [stamps[-1] + 8_000_000 + i * 40_000 for i in range(20)]
        pts = self._fed_pts(stamps, 25.0)
        self.assertTrue(all(1800 <= b - a <= 5400 for a, b in zip(pts, pts[1:], strict=False)))

    def test_repeated_timestamps_still_advance(self) -> None:
        self.assertEqual(
            self._fed_pts([1_000_000, 1_000_000, 1_040_000, 1_040_000, 1_000_000], 25.0),
            [0, 3600, 7200, 10800, 14400],
        )
        self.assertEqual(self._fed_pts([0, 0, 0, 0, 0], 20.0), [0, 4500, 9000, 13500, 18000])

    def _fed_pts(self, stamps: list[int], fps: float) -> list[int]:
        frames = [
            (b"\x00\x00\x01\x09" + bytes([i & 0xFF]) * (100 + i % 7 * 700), i)
            for i in range(len(stamps))
        ]
        with tempfile.TemporaryDirectory() as folder:
            video, index = Path(folder) / "video.h264", Path(folder) / "video.index"
            video.write_bytes(b"".join(frame for frame, _ in frames))
            index.write_bytes(
                b"".join(
                    bridge.VIDEO_INDEX.pack(len(frame), stamp)
                    for (frame, _), stamp in zip(frames, stamps, strict=True)
                )
            )
            read_fd, write_fd = os.pipe()
            captured: list[bytes] = []
            reader = threading.Thread(
                target=lambda: captured.append(os.fdopen(read_fd, "rb").read()), daemon=True
            )
            reader.start()
            process = MagicMock()
            process.poll.return_value = 0
            bridge._feed_timed_video(video, index, write_fd, process, threading.Event(), fps)
            reader.join(5)
        stream = captured[0]
        self.assertEqual(len(stream) % bridge.TS_PACKET, 0)
        packets = [stream[i : i + 188] for i in range(0, len(stream), 188)]
        self.assertTrue(all(packet[0] == 0x47 for packet in packets))
        pts = []
        payload = bytearray()
        counters = []
        for packet in packets:
            if (packet[1] & 0x1F) << 8 | packet[2] != bridge.TS_VIDEO_PID:
                continue
            counters.append(packet[3] & 0x0F)
            start = 4 + (packet[4] + 1 if packet[3] & 0x20 else 0)
            body = packet[start:]
            if packet[1] & 0x40:
                self.assertEqual(body[:4], b"\x00\x00\x01\xe0")
                t = body[9:14]
                pts.append(
                    (t[0] >> 1 & 7) << 30 | t[1] << 22 | (t[2] >> 1) << 15 | t[3] << 7 | t[4] >> 1
                )
                body = body[14:]
            payload += body
        self.assertEqual(bytes(payload), b"".join(frame for frame, _ in frames))
        self.assertEqual(counters, [i & 0x0F for i in range(len(counters))])
        return pts

    def test_newest_thumbnail_goes_first(self) -> None:
        gate = bridge._NewestFirst()
        first = datetime(2026, 9, 5, 12, 0)
        gate.acquire(first, lambda: False)
        order: list[int] = []

        def wait(hour: int) -> None:
            gate.acquire(datetime(2026, 9, 5, hour, 0), lambda: False)
            order.append(hour)
            gate.release()

        threads = [threading.Thread(target=wait, args=(hour,)) for hour in (3, 9, 6)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 5
        while len(gate.waiting) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        gate.release()
        for thread in threads:
            thread.join(5)
        self.assertEqual(order, [9, 6, 3])

    def test_waiting_thumbnail_gives_way_to_a_viewer(self) -> None:
        gate = bridge._NewestFirst()
        gate.acquire(datetime(2026, 9, 5, 12, 0), lambda: False)
        with self.assertRaises(bridge.ThumbnailBusy):
            gate.acquire(datetime(2026, 9, 5, 13, 0), lambda: True)
        self.assertEqual(gate.waiting, [])
        gate.release()
        gate.acquire(datetime(2026, 9, 5, 14, 0), lambda: False)
        gate.release()

    def test_growing_playlist_is_not_played_as_live(self) -> None:
        playlist = b"#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\ns.m4s\n"
        self.assertEqual(
            bridge._hold_back(playlist, 600),
            b"#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-SERVER-CONTROL:HOLD-BACK=660\n"
            b"#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\ns.m4s\n",
        )

    def test_hls_playlist_readiness_is_sticky(self) -> None:
        with tempfile.TemporaryDirectory(dir=bridge.WORK) as directory:
            session = bridge.PlaybackSession(
                "b" * 32,
                "front_door",
                {"duration": 60, "quality": "original"},
                directory,
            )
            path = Path(directory)
            (path / "segment-00000.m4s").write_bytes(b"x")
            (path / "index.m3u8").write_text(
                "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:4.2,\nsegment-00000.m4s\n",
                encoding="utf-8",
            )
            self.assertTrue(session.playlist_ready())
            (path / "index.m3u8").unlink()
            self.assertTrue(session.playlist_ready())

    def test_hls_encode_forces_segment_length_gop(self) -> None:
        _, out = bridge.video_args("original", "software", 25)
        self.assertIn("libx264", out)
        self.assertEqual(out[out.index("-g") + 1], "25")
        self.assertIn("-force_key_frames", out)
        self.assertIn("-sc_threshold", out)

    def test_hls_encode_declares_the_measured_frame_rate(self) -> None:
        session = bridge.PlaybackSession(
            "d" * 32, "front_door", {"duration": 60, "quality": "original", "gain_db": 0}, "/tmp"
        )
        session.source_fps = 27.6
        for mode, metadata in (
            ("software", "h264_metadata=tick_rate=55.200:level=auto"),
            ("vaapi", "h264_metadata=tick_rate=55.200:level=auto"),
            ("copy", None),
        ):
            session.video = mode
            command = bridge._hls_command("pipe:3", None, session)
            self.assertEqual(command[command.index("-enc_time_base:v") + 1], "1/90000")
            if metadata is None:
                self.assertNotIn("-bsf:v", command)
            else:
                self.assertEqual(command[command.index("-bsf:v") + 1], metadata)

    def test_timing_probe_uses_reported_fps_and_audio_without_waiting_full_legacy_deadline(
        self,
    ) -> None:
        class RunningProcess:
            @staticmethod
            def poll():
                return None

        with tempfile.TemporaryDirectory(dir=bridge.WORK) as directory:
            path = Path(directory)
            timing = {
                "video_frames": bridge.HLS_TIMING_SAMPLE_FRAMES,
                "audio_frames": bridge.HLS_TIMING_SAMPLE_FRAMES - 1,
                "first_video_time_us": 1_000_000,
                "last_video_time_us": 1_000_000,
                "first_audio_time_us": 1_253_000,
                "last_audio_time_us": 1_600_000,
                "source_fps": 25.0,
                "has_audio": True,
            }
            (path / "timing.json").write_text(json.dumps(timing), encoding="utf-8")
            phases: list[str] = []
            started = __import__("time").monotonic()
            fps, offset, has_audio = bridge._wait_for_capture_timing(
                path,
                RunningProcess(),
                __import__("threading").Event(),
                phase_callback=phases.append,
            )
            elapsed = __import__("time").monotonic() - started
            self.assertLess(elapsed, 0.5)
            self.assertAlmostEqual(fps, 25.0)
            self.assertEqual(offset, 253)
            self.assertTrue(has_audio)
            self.assertEqual(phases, ["Measuring archive frame timing"])

    def test_timing_probe_defaults_are_short_after_first_video(self) -> None:
        self.assertEqual(bridge.HLS_FIRST_MEDIA_TIMEOUT_SECONDS, 30.0)
        self.assertEqual(bridge.HLS_TIMING_MAX_SECONDS, 2.5)
        self.assertEqual(bridge.HLS_AUDIO_PROBE_MEDIA_SECONDS, 2.0)

    def test_recording_audio_defaults_to_auto_and_learns_positive_capability(self) -> None:
        capability = bridge._camera_capabilities_path("front_door")
        capability.unlink(missing_ok=True)
        self.assertEqual(bridge.recording_audio_mode("front_door"), "auto")
        self.assertFalse(bridge._learned_archive_audio("front_door"))
        bridge._remember_archive_audio("front_door")
        self.assertTrue(bridge._learned_archive_audio("front_door"))

    def test_archive_audio_alignment_uses_source_timeline(self) -> None:
        timing = {
            "first_video_time_us": 1_000_000,
            "last_video_time_us": 3_100_000,
            "first_audio_time_us": 3_050_000,
        }
        self.assertEqual(bridge._audio_video_elapsed_samples(timing), 16_800)
        self.assertEqual(bridge._audio_offset_samples(timing), 16_400)
        self.assertAlmostEqual(bridge._video_media_elapsed_seconds(timing), 2.1)

    def test_archive_audio_capability_is_per_camera(self) -> None:
        front = bridge._camera_capabilities_path("front_door")
        garage = bridge._camera_capabilities_path("garage")
        front.unlink(missing_ok=True)
        garage.unlink(missing_ok=True)
        bridge._remember_archive_audio("front_door")
        self.assertTrue(bridge._learned_archive_audio("front_door"))
        self.assertFalse(bridge._learned_archive_audio("garage"))

    def test_hls_feeder_alignment_prevents_double_positive_delay(self) -> None:
        with tempfile.TemporaryDirectory(dir=bridge.WORK) as directory:
            session = bridge.PlaybackSession(
                "c" * 32,
                "front_door",
                {"duration": 60, "quality": "original", "gain_db": 0},
                directory,
            )
            session.source_fps = 25.0
            session.has_audio = True
            session.audio_offset_ms = 2053
            session.audio_alignment_in_feeder = True
            session.video = "software"
            command = bridge._hls_command("pipe:3", "pipe:4", session)
            joined = " ".join(command)
            self.assertNotIn("adelay=2053", joined)
            self.assertIn("aresample=async=1:first_pts=0", joined)


if __name__ == "__main__":
    unittest.main()
