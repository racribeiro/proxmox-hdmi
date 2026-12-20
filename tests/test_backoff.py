import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "player"))

from backoff import MAX_BACKOFF_SECONDS, retry_delay  # noqa: E402


class RetryDelayTest(unittest.TestCase):
    def test_the_delay_doubles_from_the_base_with_each_consecutive_failure(self):
        self.assertEqual([retry_delay(5, n) for n in range(1, 6)], [5, 10, 20, 40, 80])

    def test_the_delay_stops_growing_at_the_cap_however_many_failures(self):
        self.assertEqual(MAX_BACKOFF_SECONDS, 300)
        self.assertEqual([retry_delay(5, n) for n in (6, 7, 8)], [160, 300, 300])
        self.assertEqual(retry_delay(5, 10_000), 300)
