import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "player"))

from buffering import Buffering  # noqa: E402


class BufferingTest(unittest.TestCase):
    def test_pauses_once_when_below_100_and_resumes_once_at_100(self):
        buffering = Buffering()
        self.assertEqual([buffering.report("q", p) for p in (0, 40, 99, 100, 100)], ["pause", None, None, "resume", None])

    def test_a_pipeline_that_was_never_below_100_is_not_paused(self):
        self.assertIsNone(Buffering().report("q", 100))

    def test_resumes_only_when_every_element_that_reported_is_at_100(self):
        buffering = Buffering()
        self.assertEqual(buffering.report("video", 10), "pause")
        self.assertIsNone(buffering.report("audio", 100))
        self.assertIsNone(buffering.report("audio", 30))
        self.assertIsNone(buffering.report("video", 100))
        self.assertEqual(buffering.report("audio", 100), "resume")

    def test_a_live_pipeline_is_never_paused(self):
        buffering = Buffering()
        buffering.live = True
        self.assertEqual([buffering.report("q", p) for p in (0, 100)], [None, None])
