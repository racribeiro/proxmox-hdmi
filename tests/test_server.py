import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("PLAYER_TOKEN", "x" * 24)
os.environ["PLAYER_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "player"))

import pipelines  # noqa: E402
import server  # noqa: E402


class ValidateTest(unittest.TestCase):
    def test_accepts_rtsp_stream(self):
        uri = "rtsp://127.0.0.1:8554/df8315e1-4d5a-4ee8-a90a-3192ff99d0bf"
        self.assertEqual(server.validate({"kind": "stream", "uri": uri}), {"kind": "stream", "uri": uri})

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

    def test_kms_names_cannot_add_pipeline_elements(self):
        with mock.patch.dict(os.environ, {"PLAYER_KMS_DRIVER": "i915 ! filesink location=/x"}):
            with self.assertRaisesRegex(SystemExit, "PLAYER_KMS_DRIVER"):
                server.env_kms_name("PLAYER_KMS_DRIVER")
        with mock.patch.dict(os.environ, {"PLAYER_KMS_BUS_ID": "pci:0000:00:02.0"}):
            self.assertEqual(server.env_kms_name("PLAYER_KMS_BUS_ID"), "pci:0000:00:02.0")


SOURCES = [{"kind": "off"}, {"kind": "image", "name": "a.png"}, {"kind": "stream", "uri": "rtsp://h/a"}]


class PipelineTest(unittest.TestCase):
    def test_every_source_ends_in_the_shared_channel(self):
        for source in SOURCES:
            desc = pipelines.source_description(source, server.IMAGES)
            self.assertIn("intervideosink channel=hdmi", desc)
            self.assertNotIn("kmssink", desc)

    def test_display_reads_the_channel_and_feeds_hdmi_and_preview(self):
        desc = pipelines.display_description("/run/preview")
        self.assertTrue(desc.startswith("intervideosrc channel=hdmi "))
        self.assertIn("multifilesink location=/run/preview/%06d.jpg", desc)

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
            desc = pipelines.source_description(source, server.IMAGES, 1280, 720)
            self.assertIn("width=1280,height=720", desc)
            self.assertNotIn("1920", desc)

    def test_preview_keeps_the_display_aspect_ratio(self):
        self.assertIn("width=640,height=480", pipelines.display_description("/run/preview", width=1280, height=960))

    def test_no_nvidia_element_is_named(self):
        descs = [pipelines.display_description("/run/preview")]
        descs += [pipelines.source_description(s, server.IMAGES) for s in SOURCES]
        for desc in descs:
            self.assertNotRegex(desc, r"nv(v4l2|vidconv|h26|jpeg)|cuda")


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


if __name__ == "__main__":
    unittest.main()
