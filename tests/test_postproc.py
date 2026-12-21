import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "player"))

import pipelines  # noqa: E402
import postproc  # noqa: E402

STREAM = {"kind": "stream", "uri": "rtsp://h/a"}
SOFTWARE = (
    "videoconvert ! videoscale add-borders=true "
    "! video/x-raw,format=BGRx,width=1280,height=720,pixel-aspect-ratio=1/1"
)
GPU = (
    "videoconvert ! vapostproc add-borders=true "
    "! video/x-raw,format=BGRx,width=1280,height=720,pixel-aspect-ratio=1/1"
)


class FakeGst:
    State = types.SimpleNamespace(PLAYING="PLAYING", NULL="NULL")
    MessageType = types.SimpleNamespace(ERROR=1, EOS=2)
    SECOND = 1000

    def __init__(self, message=None, parse_error=None):
        self.message, self.error, self.descriptions, self.states = message, parse_error, [], []

    def parse_launch(self, description):
        self.descriptions.append(description)
        if self.error:
            raise self.error
        return types.SimpleNamespace(
            set_state=self.states.append,
            get_bus=lambda: types.SimpleNamespace(timed_pop_filtered=lambda _timeout, _mask: self.message),
        )


def message(kind):
    error = types.SimpleNamespace(message="not-negotiated")
    return types.SimpleNamespace(type=kind, parse_error=lambda: (error, ""))


class ProbeTest(unittest.TestCase):
    def test_a_description_that_does_not_parse_selects_software(self):
        self.assertFalse(postproc.gpu_postproc(FakeGst(parse_error=RuntimeError("no element")), 1280, 720, {}))

    def test_a_probe_that_ends_in_an_error_selects_software(self):
        gst = FakeGst(message(FakeGst.MessageType.ERROR))
        self.assertFalse(postproc.gpu_postproc(gst, 1280, 720, {}))
        self.assertEqual(gst.states[-1], "NULL")

    def test_a_probe_that_ends_in_eos_selects_the_gpu(self):
        gst = FakeGst(message(FakeGst.MessageType.EOS))
        self.assertTrue(postproc.gpu_postproc(gst, 1280, 720, {}))
        self.assertIn(postproc.scale_chain(1280, 720, True), gst.descriptions[0])

    def test_a_probe_that_times_out_selects_software(self):
        self.assertFalse(postproc.gpu_postproc(FakeGst(), 1280, 720, {}))

    def test_env_forces_software_without_probing(self):
        gst = FakeGst(message(FakeGst.MessageType.EOS))
        self.assertFalse(postproc.gpu_postproc(gst, 1280, 720, {"PLAYER_VA_POSTPROC": "0"}))
        self.assertEqual(gst.descriptions, [])


class BranchTest(unittest.TestCase):
    def test_video_branch_uses_the_chain_the_caller_chose(self):
        for gpu, chain in ((True, GPU), (False, SOFTWARE)):
            _, branches = pipelines.source_description(STREAM, Path("/images"), 1280, 720, gpu_scale=gpu)
            self.assertTrue(branches["video"].startswith(f"{chain} ! intervideosink"))


if __name__ == "__main__":
    unittest.main()
