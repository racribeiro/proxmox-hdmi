import http.client
import ipaddress
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

os.environ.setdefault("PLAYER_TOKEN", "x" * 24)
os.environ["PLAYER_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "player"))

import looping  # noqa: E402
import pipelines  # noqa: E402
import server  # noqa: E402
import streams as streams_module  # noqa: E402
from buffering import STALL_SECONDS  # noqa: E402
from streams import StreamStore  # noqa: E402


class ValidateTest(unittest.TestCase):
    def test_accepts_rtsp_stream(self):
        uri = "rtsp://127.0.0.1:8554/df8315e1-4d5a-4ee8-a90a-3192ff99d0bf"
        self.assertEqual(
            server.validate({"kind": "stream", "uri": uri}), {"kind": "stream", "uri": uri, "loop": False}
        )

    def test_stream_loop_is_kept_when_a_real_boolean(self):
        for loop in (True, False):
            source = server.validate({"kind": "stream", "uri": "rtsp://h/a", "loop": loop})
            self.assertIs(source["loop"], loop)

    def test_stream_loop_that_is_not_a_boolean_is_rejected(self):
        for loop in ("true", 1, 0, None, [], {}):
            with self.assertRaisesRegex(ValueError, "loop"):
                server.validate({"kind": "stream", "uri": "rtsp://h/a", "loop": loop})

    def test_loop_is_dropped_for_image_and_off(self):
        server.IMAGES.mkdir(parents=True, exist_ok=True)
        (server.IMAGES / "a.png").write_bytes(b"x")
        self.assertEqual(server.validate({"kind": "off", "loop": True}), {"kind": "off"})
        self.assertEqual(
            server.validate({"kind": "image", "name": "a.png", "loop": True}), {"kind": "image", "name": "a.png"}
        )

    def test_saved_source_without_loop_loads_as_not_looping(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(server, "STATE_FILE", Path(tmp) / "state.json"):
            server.STATE_FILE.write_text('{"kind": "stream", "uri": "rtsp://h/a"}')
            self.assertEqual(server.load_source(), {"kind": "stream", "uri": "rtsp://h/a", "loop": False})
            server.save_source({"kind": "stream", "uri": "rtsp://h/a", "loop": True})
            self.assertIs(server.load_source()["loop"], True)

    def test_rejects_uri_that_would_add_pipeline_elements(self):
        for uri in ["rtsp://h/a ! filesink location=/x", "rtsp://h/a\"b", "file:///etc/passwd"]:
            with self.assertRaises(ValueError):
                server.validate({"kind": "stream", "uri": uri})

    def test_rejects_image_outside_store(self):
        server.IMAGES.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(ValueError):
            server.validate({"kind": "image", "name": "../state.json"})
        (server.IMAGES / "a.png").write_bytes(b"x")
        self.assertEqual(server.validate({"kind": "image", "name": "a.png"}), {"kind": "image", "name": "a.png"})

    def test_rejects_json_that_is_not_an_object(self):
        for source in [[], "x", None, 5]:
            with self.assertRaises(ValueError):
                server.validate(source)


class LoopDecisionTest(unittest.TestCase):
    def decide(self, loop, uptime, seek_ok):
        calls = []
        action = looping.eos_action(loop, uptime, lambda: calls.append(1) or seek_ok)
        return action, len(calls)

    def test_without_loop_it_is_the_normal_retry_and_never_seeks(self):
        self.assertEqual(self.decide(False, 60, True), ("retry", 0))

    def test_loop_seeks_when_the_source_played_long_enough(self):
        self.assertEqual(self.decide(True, 60, True), ("seek", 1))

    def test_loop_rebuilds_at_once_when_the_seek_fails(self):
        self.assertEqual(self.decide(True, 60, False), ("rebuild", 1))

    def test_an_immediate_second_end_falls_back_to_retry_without_seeking(self):
        self.assertEqual(self.decide(True, looping.MIN_LOOP_SECONDS - 0.01, True), ("retry", 0))
        self.assertEqual(self.decide(True, looping.MIN_LOOP_SECONDS, True), ("seek", 1))


class ErrorDecisionTest(unittest.TestCase):
    def test_error_right_after_our_own_seek_rebuilds_at_once_when_looping(self):
        self.assertEqual(looping.error_action(True, 0.3), "rebuild")
        self.assertEqual(looping.error_action(True, looping.SEEK_ERROR_SECONDS), "retry")

    def test_other_errors_take_the_normal_retry(self):
        self.assertEqual(looping.error_action(True, None), "retry")
        self.assertEqual(looping.error_action(False, 0.3), "retry")


def source_text(source, *args):
    desc, branches = pipelines.source_description(source, server.IMAGES, *args)
    return " ".join([desc, *(branches or {}).values()])


def kmssink(desc):
    return desc.split("kmssink", 1)[1].split(" t. ", 1)[0]


class EnvTest(unittest.TestCase):
    def test_size_must_be_a_positive_integer(self):
        for bad in ["abc", "0", "-5", "19.2"]:
            with mock.patch.dict(os.environ, {"PLAYER_WIDTH": bad}):
                with self.assertRaisesRegex(SystemExit, "PLAYER_WIDTH must be a positive integer"):
                    server.env_positive_int("PLAYER_WIDTH", "1920")
        with mock.patch.dict(os.environ, {"PLAYER_WIDTH": "1280"}):
            self.assertEqual(server.env_positive_int("PLAYER_WIDTH", "1920"), 1280)

    def test_bind_defaults_to_every_ipv4_interface(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("PLAYER_BIND", None)
            self.assertEqual(str(server.env_bind_address()), "0.0.0.0")

    def test_bind_accepts_ipv4_and_ipv6_addresses(self):
        for raw, version in [("192.168.1.5", 4), ("::1", 6)]:
            with mock.patch.dict(os.environ, {"PLAYER_BIND": raw}):
                address = server.env_bind_address()
                self.assertEqual((str(address), address.version), (raw, version))

    def test_bind_rejects_anything_but_an_ip_address(self):
        for bad in ["localhost", "10.0.0.256", "10.0.0.1:8092", "0.0.0.0/0"]:
            with mock.patch.dict(os.environ, {"PLAYER_BIND": bad}):
                with self.assertRaisesRegex(SystemExit, "PLAYER_BIND must be an IPv4 or IPv6 address"):
                    server.env_bind_address()

    def test_an_empty_bind_means_every_interface(self):
        with mock.patch.dict(os.environ, {"PLAYER_BIND": ""}):
            self.assertEqual(str(server.env_bind_address()), "0.0.0.0")

    def test_bind_keeps_an_ipv6_scope(self):
        with mock.patch.dict(os.environ, {"PLAYER_BIND": "fe80::1%eth0"}):
            self.assertEqual(str(server.env_bind_address()), "fe80::1%eth0")

    def test_an_address_the_host_does_not_have_stops_with_a_message(self):
        with self.assertRaisesRegex(SystemExit, r"cannot listen on 192\.0\.2\.1 port 0: "):
            server.listen(ipaddress.ip_address("192.0.2.1"), 0)

    def test_listens_on_a_local_address(self):
        httpd = server.listen(ipaddress.ip_address("127.0.0.1"), 0)
        self.addCleanup(httpd.server_close)
        self.assertEqual(httpd.server_address[0], "127.0.0.1")

    def test_kms_names_cannot_add_pipeline_elements(self):
        with mock.patch.dict(os.environ, {"PLAYER_KMS_DRIVER": "i915 ! filesink location=/x"}):
            with self.assertRaisesRegex(SystemExit, "PLAYER_KMS_DRIVER"):
                server.env_kms_name("PLAYER_KMS_DRIVER")
        with mock.patch.dict(os.environ, {"PLAYER_KMS_BUS_ID": "pci:0000:00:02.0"}):
            self.assertEqual(server.env_kms_name("PLAYER_KMS_BUS_ID"), "pci:0000:00:02.0")


class DisplaySizeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for target, path in [("HOST_DRM", self.root / "host"), ("SYSFS_DRM", self.root / "drm")]:
            patcher = mock.patch.object(server, target, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.root / "drm").mkdir()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PLAYER_WIDTH", None)
        os.environ.pop("PLAYER_HEIGHT", None)

    def connector(self, name, status, **files):
        path = self.root / "drm" / name
        path.mkdir()
        (path / "status").write_text(status + "\n")
        for file, text in files.items():
            (path / file).write_text(text)

    def test_modes_file_gives_the_preferred_mode_of_a_connected_connector(self):
        self.connector("card1-HDMI-A-1", "connected", modes="3840x2160\n1920x1080\n")
        self.assertEqual(server.display_size(), (3840, 2160))

    def test_a_mode_file_that_is_not_text_is_skipped(self):
        self.connector("card1-HDMI-A-1", "connected", modes="3840x2160\n")
        (self.root / "drm" / "card1-HDMI-A-1" / "mode").write_bytes(b"\xff\xfe")
        self.assertEqual(server.display_size(), (3840, 2160))

    def test_mode_file_wins_over_modes_and_disconnected_connectors_are_skipped(self):
        self.connector("card1-DP-1", "disconnected", modes="1280x720\n")
        self.connector("card1-HDMI-A-1", "connected", modes="3840x2160\n")
        self.connector("card1-HDMI-A-2", "connected", mode="2560x1440\n")
        self.assertEqual(server.display_size(), (2560, 1440))
        (self.root / "drm" / "card1-HDMI-A-2" / "mode").unlink()
        self.assertEqual(server.display_size(), (3840, 2160))

    def test_interlaced_or_malformed_first_line_is_ignored(self):
        self.connector("card1-HDMI-A-1", "connected", modes="1920x1080i\n1920x1080\n")
        self.assertIsNone(server.display_size())

    def test_explicit_size_wins_over_a_detected_one(self):
        self.connector("card1-HDMI-A-1", "connected", modes="3840x2160\n")
        self.assertEqual(server.display_dimensions(), (3840, 2160))
        with mock.patch.dict(os.environ, {"PLAYER_WIDTH": "1920", "PLAYER_HEIGHT": "1080"}):
            self.assertEqual(server.display_dimensions(), (1920, 1080))

    def test_nothing_detected_or_set_falls_back_to_1080p(self):
        self.assertEqual(server.display_dimensions(), (1920, 1080))


SOURCES = [{"kind": "off"}, {"kind": "image", "name": "a.png"}, {"kind": "stream", "uri": "rtsp://h/a"}]


class PipelineTest(unittest.TestCase):
    def test_every_source_ends_in_the_shared_channel(self):
        for source in SOURCES:
            desc = source_text(source)
            self.assertIn("intervideosink channel=hdmi", desc)
            self.assertNotIn("kmssink", desc)

    def test_display_reads_the_channel_and_feeds_hdmi_and_preview(self):
        desc = pipelines.display_description("/run/preview")
        self.assertTrue(desc.startswith("intervideosrc channel=hdmi "))
        self.assertIn("multifilesink location=/run/preview/%06d.jpg", desc)

    def test_display_holds_the_last_frame_past_a_stall_and_starts_with_the_marker_hidden(self):
        desc = pipelines.display_description("/run/preview")
        self.assertIn(f"intervideosrc channel=hdmi timeout={(STALL_SECONDS + 5) * 10**9} ", desc)
        marker = desc.split("gdkpixbufoverlay ")[1].split(" ! tee")[0]
        self.assertIn(f"name={pipelines.MARKER} ", marker)
        self.assertIn("alpha=0 ", marker)
        self.assertTrue(pipelines.MARKER_PNG.is_file())
        self.assertLess(desc.index("gdkpixbufoverlay"), desc.index("tee name=t"))

    def test_marker_scales_with_the_output(self):
        small = pipelines.display_description("/run/preview", width=1920, height=1080)
        large = pipelines.display_description("/run/preview", width=3840, height=2160)
        self.assertIn("overlay-width=240 overlay-height=72 offset-x=-40 offset-y=40", small)
        self.assertIn("overlay-width=480 overlay-height=144 offset-x=-80 offset-y=80", large)

    def test_kmssink_has_no_device_selection_by_default(self):
        sink = kmssink(pipelines.display_description("/run/preview"))
        self.assertNotIn("driver-name", sink)
        self.assertNotIn("bus-id", sink)

    def test_kmssink_takes_optional_driver_and_bus_id(self):
        desc = pipelines.display_description("/run/preview", driver="i915", bus_id="pci:0000:00:02.0")
        self.assertIn("kmssink driver-name=i915 bus-id=pci:0000:00:02.0 ", desc)

    def test_kmssink_waits_for_vsync_unless_asked_not_to(self):
        self.assertNotIn("skip-vsync", kmssink(pipelines.display_description("/run/preview")))
        self.assertIn("skip-vsync=true", kmssink(pipelines.display_description("/run/preview", skip_vsync=True)))

    def test_resolution_is_configurable(self):
        display = pipelines.display_description("/run/preview", width=1280, height=720)
        self.assertIn("width=1280,height=720,framerate=30/1", display)
        self.assertIn("width=640,height=360", display)
        for source in SOURCES:
            desc = source_text(source, 1280, 720)
            self.assertIn("width=1280,height=720", desc)
            self.assertNotIn("1920", desc)

    def test_preview_keeps_the_display_aspect_ratio(self):
        self.assertIn("width=640,height=480", pipelines.display_description("/run/preview", width=1280, height=960))

    def test_no_nvidia_element_is_named(self):
        descs = [pipelines.display_description("/run/preview")]
        descs += [source_text(s) for s in SOURCES]
        for desc in descs:
            self.assertNotRegex(desc, r"nv(v4l2|vidconv|h26|jpeg)|cuda")


STREAM = {"kind": "stream", "uri": "rtsp://h/a"}


class AudioPipelineTest(unittest.TestCase):
    def test_stream_links_its_branches_on_pad_added_not_in_the_description(self):
        desc, branches = pipelines.source_description(STREAM, server.IMAGES)
        self.assertEqual(desc, "uridecodebin name=d uri=rtsp://h/a")
        self.assertEqual(set(branches), {"video", "audio", "discard"})
        self.assertIn("interaudiosink channel=hdmi async=false", branches["audio"])
        self.assertIn(pipelines.AUDIO_CAPS, branches["audio"])
        self.assertIn("fakesink", branches["discard"])

    def test_video_is_letterboxed_to_square_pixels_not_stretched(self):
        _, branches = pipelines.source_description(STREAM, server.IMAGES, width=1280, height=720)
        self.assertIn(
            "videoscale add-borders=true ! video/x-raw,format=BGRx,width=1280,height=720,pixel-aspect-ratio=1/1 ",
            branches["video"],
        )

    def test_image_and_off_sources_have_no_branches(self):
        for source in SOURCES[:2]:
            self.assertIsNone(pipelines.source_description(source, server.IMAGES)[1])

    def test_branch_for_takes_the_first_video_and_audio_pad_and_discards_the_rest(self):
        self.assertEqual(pipelines.branch_for("video/x-raw", set()), "video")
        self.assertEqual(pipelines.branch_for("audio/x-raw", {"video"}), "audio")
        self.assertEqual(pipelines.branch_for("video/x-raw", {"video"}), "discard")
        self.assertEqual(pipelines.branch_for("audio/x-raw", {"audio"}), "discard")
        self.assertEqual(pipelines.branch_for("text/x-raw", set()), "discard")
        self.assertEqual(pipelines.branch_for("video/x-h264", set()), "discard")

    def test_output_pipeline_has_no_device_and_does_not_provide_the_clock(self):
        desc = pipelines.audio_output_description()
        self.assertTrue(desc.startswith("interaudiosrc channel=hdmi "))
        self.assertIn("volume name=vol ! alsasink name=out provide-clock=false", desc)
        self.assertNotIn("device", desc)

    def test_av_offset_delays_the_video_when_positive_and_the_audio_when_negative(self):
        _, ahead = pipelines.source_description(STREAM, server.IMAGES, av_offset_ms=120)
        self.assertIn("intervideosink channel=hdmi ts-offset=120000000", ahead["video"])
        self.assertNotIn("ts-offset", ahead["audio"])
        _, behind = pipelines.source_description(STREAM, server.IMAGES, av_offset_ms=-80)
        self.assertIn("async=false ts-offset=80000000", behind["audio"])
        self.assertNotIn("ts-offset", behind["video"])
        _, none = pipelines.source_description(STREAM, server.IMAGES)
        self.assertNotIn("ts-offset", none["video"] + none["audio"])


class PreviewTest(unittest.TestCase):
    def test_serves_newest_complete_frame_in_numeric_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(server, "PREVIEW", Path(tmp)):
                (server.PREVIEW / "999999.jpg").write_bytes(b"old\xff\xd9")
                (server.PREVIEW / "1000000.jpg").write_bytes(b"new\xff\xd9")
                self.assertEqual(server.latest_preview(), b"new\xff\xd9")
                (server.PREVIEW / "1000001.jpg").write_bytes(b"partial")
                self.assertEqual(server.latest_preview(), b"new\xff\xd9")

    def test_clear_preview_drops_frames_so_a_rebuilt_display_is_not_outranked(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(server, "PREVIEW", Path(tmp)):
            (server.PREVIEW / "000050.jpg").write_bytes(b"stale\xff\xd9")
            server.clear_preview()
            (server.PREVIEW / "000000.jpg").write_bytes(b"fresh\xff\xd9")
            self.assertEqual(server.latest_preview(), b"fresh\xff\xd9")


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "streams.json"
        patcher = mock.patch.object(server, "streams", StreamStore(self.file))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def call(self, method, path, body=None, token=server.TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=10)
        data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        conn.request(method, path, data, headers)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, json.loads(raw) if raw else None


class StreamsApiTest(ApiTestCase):
    def raw_post(self, content_length, body):
        with socket.create_connection(("127.0.0.1", self.httpd.server_port), timeout=5) as sock:
            head = f"POST /api/streams HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {server.TOKEN}\r\nContent-Length: {content_length}\r\n\r\n"
            sock.sendall(head.encode() + body)
            sock.shutdown(socket.SHUT_WR)
            reply = b""
            while chunk := sock.recv(4096):
                reply += chunk
        return int(reply.split(b" ", 2)[1])

    def create(self, name="Cam", uri="rtsp://h/a"):
        status, preset = self.call("POST", "/api/streams", {"name": name, "uri": uri})
        self.assertEqual(status, 201)
        return preset

    def test_created_preset_is_listed_with_a_generated_id(self):
        preset = self.create(" Lobby cam ", "rtsp://h/lobby")
        self.assertEqual((preset["name"], preset["uri"], preset["loop"]), ("Lobby cam", "rtsp://h/lobby", False))
        self.assertTrue(preset["id"])
        self.assertEqual(self.call("GET", "/api/streams"), (200, {"streams": [preset]}))

    def test_edit_replaces_name_and_uri(self):
        preset = self.create()
        status, body = self.call("PUT", f"/api/streams/{preset['id']}", {"name": "Door", "uri": "srt://h:9000"})
        self.assertEqual(
            (status, body), (200, {"id": preset["id"], "name": "Door", "kind": "stream", "uri": "srt://h:9000", "loop": False})
        )
        self.assertEqual(self.call("GET", "/api/streams")[1]["streams"], [body])

    def test_loop_is_stored_on_create_and_changed_on_edit(self):
        status, preset = self.call("POST", "/api/streams", {"name": "Rec", "uri": "http://h/a.mp4", "loop": True})
        self.assertEqual((status, preset["loop"]), (201, True))
        self.assertEqual(self.call("GET", "/api/streams")[1]["streams"], [preset])
        status, body = self.call("PUT", f"/api/streams/{preset['id']}", {"name": "Rec", "uri": "http://h/a.mp4", "loop": False})
        self.assertEqual((status, body["loop"]), (200, False))

    def test_loop_that_is_not_a_boolean_is_400_and_stores_nothing(self):
        for loop in ["true", 1, None]:
            self.assertEqual(self.call("POST", "/api/streams", {"name": "x", "uri": "rtsp://h/a", "loop": loop})[0], 400, loop)
        preset = self.create()
        self.assertEqual(self.call("PUT", f"/api/streams/{preset['id']}", {"name": "x", "uri": "rtsp://h/a", "loop": "yes"})[0], 400)
        self.assertEqual(self.call("GET", "/api/streams")[1], {"streams": [preset]})

    def test_streams_file_from_before_loop_existed_still_loads_as_not_looping(self):
        self.file.write_text(json.dumps([{"id": "0123abcd", "name": "a", "uri": "rtsp://h/a"}]))
        self.assertEqual(
            self.call("GET", "/api/streams")[1],
            {"streams": [{"id": "0123abcd", "name": "a", "kind": "stream", "uri": "rtsp://h/a", "loop": False}]},
        )

    def test_delete_removes_the_preset(self):
        preset = self.create()
        self.assertEqual(self.call("DELETE", f"/api/streams/{preset['id']}")[0], 204)
        self.assertEqual(self.call("GET", "/api/streams"), (200, {"streams": []}))

    def test_unknown_id_is_404_for_edit_and_delete(self):
        self.assertEqual(self.call("PUT", "/api/streams/nope", {"name": "a", "uri": "rtsp://h/a"})[0], 404)
        self.assertEqual(self.call("DELETE", "/api/streams/nope")[0], 404)
        for path in ["/api/streams/", "/api/streams/..%2Fx", "/api/streams/ABCDEF12"]:
            self.assertEqual(self.call("DELETE", path)[0], 404, path)

    def test_uri_that_would_add_pipeline_elements_is_400(self):
        for uri in ["rtsp://h/a ! fakesink", "rtsp://h/a\"b", "file:///etc/passwd", 5, None]:
            status, body = self.call("POST", "/api/streams", {"name": "x", "uri": uri})
            self.assertEqual(status, 400, uri)
            self.assertIn("error", body)
        self.assertEqual(self.call("GET", "/api/streams")[1], {"streams": []})

    def test_bad_names_are_400(self):
        for name in ["", "   ", "x" * 61, "a\nb", "a\x00b", 7, None]:
            self.assertEqual(self.call("POST", "/api/streams", {"name": name, "uri": "rtsp://h/a"})[0], 400, name)

    def test_duplicate_name_is_400_ignoring_case_but_a_preset_may_keep_its_own(self):
        preset = self.create("Cam")
        self.assertEqual(self.call("POST", "/api/streams", {"name": "CAM", "uri": "rtsp://h/b"})[0], 400)
        self.assertEqual(self.call("PUT", f"/api/streams/{preset['id']}", {"name": "CAM", "uri": "rtsp://h/b"})[0], 200)

    def test_body_that_is_not_a_json_object_is_400(self):
        for body in [b"[]", b'"x"', b"null", b"{", b""]:
            self.assertEqual(self.call("POST", "/api/streams", body)[0], 400, body)

    def test_negative_content_length_is_400_and_stores_nothing(self):
        self.assertEqual(self.raw_post(-1, b'{"name": "a", "uri": "rtsp://h/a"}'), 400)
        self.assertEqual(self.call("GET", "/api/streams")[1], {"streams": []})

    def test_body_shorter_than_content_length_is_400_and_stores_nothing(self):
        self.assertEqual(self.raw_post(500, b'{"name": "a", "uri": "rtsp://h/a"}'), 400)
        self.assertEqual(self.call("GET", "/api/streams")[1], {"streams": []})

    def test_more_than_the_cap_is_400(self):
        with mock.patch.object(streams_module, "MAX_PRESETS", 2):
            self.create("a")
            self.create("b")
            self.assertEqual(self.call("POST", "/api/streams", {"name": "c", "uri": "rtsp://h/c"})[0], 400)

    def test_missing_or_wrong_token_is_401(self):
        self.assertEqual(self.call("GET", "/api/streams", token=None)[0], 401)
        self.assertEqual(self.call("POST", "/api/streams", {"name": "a", "uri": "rtsp://h/a"}, token="wrong")[0], 401)
        self.assertEqual(self.call("DELETE", "/api/streams/x", token="wrong")[0], 401)
        self.assertEqual(self.call("PUT", "/api/streams/x", {"name": "a", "uri": "rtsp://h/a"}, token=None)[0], 401)
        for path in ["/api/streams/", "/api/streams/..%2Fx"]:
            self.assertEqual(self.call("DELETE", path, token=None)[0], 401, path)

    def test_unparsable_file_is_moved_aside_not_wiped_by_the_next_write(self):
        self.file.write_text("{not json")
        self.assertEqual(self.call("GET", "/api/streams"), (200, {"streams": []}))
        self.create()
        self.assertEqual(self.file.with_name("streams.json.bad").read_text(), "{not json")

    def test_entries_without_string_fields_are_dropped(self):
        good = {"id": "0123abcd", "name": "a", "kind": "stream", "uri": "rtsp://h/a", "loop": False}
        self.file.write_text(json.dumps([good, {"id": 1, "name": "b", "uri": "x"}, "x", {"id": "ffffffff"}]))
        self.assertEqual(self.call("GET", "/api/streams")[1], {"streams": [good]})

    def test_unwritable_store_is_500(self):
        server.streams.path = self.file.parent / "missing" / "streams.json"
        status, body = self.call("POST", "/api/streams", {"name": "a", "uri": "rtsp://h/a"})
        self.assertEqual(status, 500)
        self.assertIn("error", body)

    def test_saved_file_is_private(self):
        self.create()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)

    def test_a_stale_part_file_does_not_loosen_the_saved_file_mode(self):
        part = self.file.with_name(self.file.name + ".part")
        part.write_text("old")
        part.chmod(0o644)
        self.create()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)

    def test_presets_survive_a_reload_of_the_store(self):
        preset = self.create()
        self.assertEqual(StreamStore(self.file).list(), [preset])


DEVICE = {"id": "hw:CARD=PCH,DEV=3", "card": 0, "card_id": "PCH", "card_name": "HDA Intel PCH",
          "device": 3, "name": "HDMI 0", "hdmi": True, "connected": True}


class AudioSettingsTest(unittest.TestCase):
    def test_saved_choice_overrides_the_env_default_and_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(server, "AUDIO_FILE", Path(tmp) / "audio.json"), \
                mock.patch.object(server, "AUDIO_DEFAULT", "hw:CARD=PCH,DEV=3"):
            self.assertEqual(server.load_audio(), "hw:CARD=PCH,DEV=3")
            server.save_audio("none", 100, False)
            self.assertEqual(server.load_audio(), "none")

    def test_corrupt_or_unsafe_file_falls_back_to_the_default(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(server, "AUDIO_FILE", Path(tmp) / "audio.json"):
            for text in ["{not json", "[]", '{"device": 5}', '{"device": "file:\'/x\'"}', "{}"]:
                server.AUDIO_FILE.write_text(text)
                self.assertEqual(server.load_audio(), "auto", text)

    def test_env_default_is_checked_at_startup(self):
        with mock.patch.dict(os.environ, {"PLAYER_AUDIO_DEVICE": "file:'/x'"}):
            with self.assertRaisesRegex(SystemExit, "PLAYER_AUDIO_DEVICE"):
                server.env_audio_device("PLAYER_AUDIO_DEVICE")
        with mock.patch.dict(os.environ, {"PLAYER_AUDIO_DEVICE": "hw:CARD=PCH,DEV=3"}):
            self.assertEqual(server.env_audio_device("PLAYER_AUDIO_DEVICE"), "hw:CARD=PCH,DEV=3")
        with mock.patch.dict(os.environ, {"PLAYER_AUDIO_DEVICE": ""}):
            self.assertEqual(server.env_audio_device("PLAYER_AUDIO_DEVICE"), "auto")

    def test_av_offset_must_be_an_integer(self):
        with mock.patch.dict(os.environ, {"PLAYER_AV_OFFSET_MS": "abc"}):
            with self.assertRaisesRegex(SystemExit, "PLAYER_AV_OFFSET_MS"):
                server.env_int("PLAYER_AV_OFFSET_MS", 0)
        with mock.patch.dict(os.environ, {"PLAYER_AV_OFFSET_MS": "-40"}):
            self.assertEqual(server.env_int("PLAYER_AV_OFFSET_MS", 0), -40)

    def test_av_offset_beyond_ten_seconds_is_refused(self):
        for bad in ["10001", "-10001"]:
            with mock.patch.dict(os.environ, {"PLAYER_AV_OFFSET_MS": bad}):
                with self.assertRaisesRegex(SystemExit, "PLAYER_AV_OFFSET_MS must be between"):
                    server.env_av_offset("PLAYER_AV_OFFSET_MS")
        with mock.patch.dict(os.environ, {"PLAYER_AV_OFFSET_MS": "-10000"}):
            self.assertEqual(server.env_av_offset("PLAYER_AV_OFFSET_MS"), -10000)

    def test_auto_enumerates_but_an_explicit_device_does_not(self):
        calls = []
        with mock.patch.object(server, "list_devices", lambda: calls.append(1) or ([DEVICE], None)):
            self.assertEqual(server.resolve_audio("auto"), "hw:CARD=PCH,DEV=3")
            self.assertEqual(server.resolve_audio("hw:CARD=X,DEV=1"), "hw:CARD=X,DEV=1")
            self.assertIsNone(server.resolve_audio("none"))
        self.assertEqual(len(calls), 1)


class SourceApiTest(ApiTestCase):
    def test_body_that_is_not_a_json_object_is_400(self):
        for body in [b"[]", b'"x"', b"null"]:
            self.assertEqual(self.call("POST", "/api/source", body)[0], 400, body)

    def test_deeply_nested_json_is_400(self):
        deep = b"[" * 60000
        self.assertEqual(self.call("POST", "/api/source", deep)[0], 400)
        self.assertEqual(self.call("POST", "/api/streams", deep)[0], 400)
        self.assertEqual(self.call("PUT", "/api/streams/0123abcd", deep)[0], 400)

    def test_state_that_cannot_be_saved_is_500(self):
        with mock.patch.object(server, "player", mock.Mock(set=mock.Mock(side_effect=OSError)), create=True):
            status, body = self.call("POST", "/api/source", {"kind": "off"})
        self.assertEqual(status, 500)
        self.assertIn("error", body)


class SaveSourceTest(unittest.TestCase):
    def test_state_file_is_private_and_written_in_one_piece(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            source = {"kind": "stream", "uri": "rtsp://user:secret@h/a"}
            with mock.patch.object(server, "STATE_FILE", state):
                server.save_source(source)
            self.assertEqual(state.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(state.read_text()), source)
            self.assertEqual(os.listdir(tmp), ["state.json"])


PNG = b"\x89PNG\r\n\x1a\n"
JPEG = b"\xff\xd8\xff\xe0"
MP4 = b"\x00\x00\x00\x18ftypisom"


class ImagesApiTest(ApiTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.images = Path(tmp.name)
        patcher = mock.patch.object(server, "IMAGES", self.images)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_list_leaves_out_temp_files_and_names_the_upload_route_would_refuse(self):
        for name in ["a.png", ".b.png.part", ".hidden.jpg", "has space.png"]:
            (self.images / name).write_bytes(b"x")
        self.assertEqual(self.call("GET", "/api/images"), (200, {"images": ["a.png"]}))

    def test_simultaneous_uploads_of_one_name_all_succeed(self):
        payloads = [PNG + bytes([i]) * 512 * 1024 for i in range(16)]
        statuses = []

        def put(data):
            try:
                statuses.append(self.call("PUT", "/api/images/a.png", data)[0])
            except OSError as exc:
                statuses.append(exc)

        threads = [threading.Thread(target=put, args=(data,)) for data in payloads]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
            self.assertFalse(thread.is_alive(), "an upload thread was still running after 30s")
        self.assertEqual(statuses, [201] * len(payloads))
        self.assertIn((self.images / "a.png").read_bytes(), payloads)
        self.assertEqual(os.listdir(self.images), ["a.png"])

    def test_a_large_upload_lands_intact_and_is_read_in_bounded_chunks(self):
        reads = []
        real_setup = server.Handler.setup

        class Recording:
            def __init__(self, inner):
                self.inner = inner

            def read(self, size=-1):
                reads.append(size)
                return self.inner.read(size)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        def setup(handler):
            real_setup(handler)
            handler.rfile = Recording(handler.rfile)

        data = PNG + os.urandom(3 * 1024 * 1024 + 17)
        with mock.patch.object(server.Handler, "setup", setup):
            self.assertEqual(self.call("PUT", "/api/images/a.png", data), (201, {"name": "a.png"}))
        self.assertEqual((self.images / "a.png").read_bytes(), data)
        self.assertEqual(os.listdir(self.images), ["a.png"])
        self.assertTrue(reads and 0 < max(reads) <= server.UPLOAD_CHUNK, reads)

    def test_png_jpeg_and_mp4_with_matching_bytes_are_saved(self):
        for name, data in [("a.png", PNG), ("b.jpg", JPEG), ("c.jpeg", JPEG), ("d.mp4", MP4), ("E.PNG", PNG)]:
            self.assertEqual(self.call("PUT", f"/api/images/{name}", data + b"rest"), (201, {"name": name}))
            self.assertEqual((self.images / name).read_bytes(), data + b"rest")

    def test_bytes_that_do_not_match_the_extension_are_400_and_nothing_is_stored(self):
        for name, data, kind in [
            ("x.png", b"just some text", "PNG"),
            ("x.jpg", PNG + b"rest", "JPG"),
            ("x.png", JPEG + b"rest", "PNG"),
            ("x.mp4", PNG + b"rest", "MP4"),
            ("x.png", b"", "PNG"),
            ("x.png", PNG[:5], "PNG"),
            ("x.jpeg", PNG + b"rest", "JPEG"),
        ]:
            status, body = self.call("PUT", f"/api/images/{name}", data)
            self.assertEqual((status, body), (400, {"error": f"file content is not a valid {kind}"}), (name, data))
        self.assertEqual(os.listdir(self.images), [])

    def test_a_rejected_upload_leaves_the_stored_file_of_that_name_untouched(self):
        self.assertEqual(self.call("PUT", "/api/images/a.png", PNG + b"old")[0], 201)
        self.assertEqual(self.call("PUT", "/api/images/a.png", b"not a png")[0], 400)
        self.assertEqual((self.images / "a.png").read_bytes(), PNG + b"old")

    def test_a_bad_upload_name_is_400_and_nothing_is_stored(self):
        for name in ["a.gif", "a", ".png", "a%20b.png", "a%2F..png", "a.png.txt"]:
            self.assertEqual(self.call("PUT", f"/api/images/{name}", PNG)[0], 400, name)
        self.assertEqual(os.listdir(self.images), [])

    def test_an_upload_over_the_limit_is_413_and_leaves_nothing_behind(self):
        with mock.patch.object(server, "MAX_UPLOAD", 1000):
            self.assertEqual(self.call("PUT", "/api/images/a.png", PNG + b"x" * 993)[0], 413)
            self.assertEqual(self.call("PUT", "/api/images/a.png", PNG + b"x" * 992)[0], 201)
        self.assertEqual(os.listdir(self.images), ["a.png"])

    def test_an_upload_that_cannot_be_saved_is_500_and_leaves_no_partial_file(self):
        with mock.patch.object(server.os, "replace", side_effect=OSError("disk full")):
            self.assertEqual(self.call("PUT", "/api/images/a.png", PNG + b"x" * 10), (500, {"error": "upload could not be saved"}))
        self.assertEqual(os.listdir(self.images), [])

    def test_an_upload_shorter_than_its_content_length_is_400_and_leaves_no_partial_file(self):
        with socket.create_connection(("127.0.0.1", self.httpd.server_port), timeout=5) as sock:
            head = f"PUT /api/images/a.png HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {server.TOKEN}\r\nContent-Length: 2000000\r\n\r\n"
            sock.sendall(head.encode() + PNG + b"x" * 10)
            sock.shutdown(socket.SHUT_WR)
            reply = sock.recv(4096)
        self.assertTrue(reply.startswith(b"HTTP/1.0 400"), reply)
        self.assertEqual(os.listdir(self.images), [])

    def raw_put(self, chunks, gap, length=None):
        with socket.create_connection(("127.0.0.1", self.httpd.server_port), timeout=5) as sock:
            length = sum(len(c) for c in chunks) if length is None else length
            head = f"PUT /api/images/a.png HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {server.TOKEN}\r\nContent-Length: {length}\r\n\r\n"
            sock.sendall(head.encode())
            for chunk in chunks:
                time.sleep(gap)
                sock.sendall(chunk)
            return sock.recv(4096)

    def test_a_silent_connection_is_cut_off_after_a_finite_timeout(self):
        self.assertTrue(0 < (server.Handler.timeout or 0) <= 30)
        with mock.patch.object(server.Handler, "timeout", 0.2):
            self.assertEqual(self.raw_put([], 0, length=10), b"")

    def test_upload_that_keeps_sending_outlives_the_timeout(self):
        with mock.patch.object(server.Handler, "timeout", 0.4):
            reply = self.raw_put([PNG, b"x" * 10, b"x" * 10, b"x" * 10], 0.15)
        self.assertTrue(reply.startswith(b"HTTP/1.0 201"), reply)


if __name__ == "__main__":
    unittest.main()
