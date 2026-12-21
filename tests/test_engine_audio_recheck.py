import time
import unittest
from unittest import mock

from test_engine import PlayerHarness, engine, wait_for

FIRST = "hw:CARD=PCH,DEV=3"
SECOND = "hw:CARD=PCH,DEV=7"


class AutoRecheckTest(PlayerHarness):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(engine.Recheck, "seconds", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pick = FIRST
        self.calls = []

    def resolve(self, choice):
        self.calls.append(choice)
        return self.pick if choice == "auto" else choice

    def test_auto_rebuilds_the_audio_output_when_the_pick_changes(self):
        player, _, first = self.audio_player("auto", self.resolve)
        self.assertEqual(first.device_at_start, FIRST)
        self.pick = SECOND
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual((self.pipes[3].desc, self.pipes[3].device_at_start), ("audio-out", SECOND))
        self.assertTrue(wait_for(lambda: player.status()["audio"]["active"] == SECOND))

    def test_the_volume_survives_a_rebuild_after_a_hotplug(self):
        player, _, _ = self.audio_player("auto", self.resolve)
        player.set_audio(volume=25)
        self.pick = SECOND
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual(self.pipes[3].volume_at_start, 0.25)

    def test_the_mute_survives_a_rebuild_after_a_hotplug(self):
        player, _, _ = self.audio_player("auto", self.resolve)
        player.set_audio(mute=True)
        self.pick = SECOND
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual(self.pipes[3].mute_at_start, True)

    def test_auto_leaves_the_audio_output_alone_when_the_pick_is_unchanged(self):
        self.audio_player("auto", self.resolve)
        self.assertTrue(wait_for(lambda: len(self.calls) >= 4))
        self.assertEqual(len(self.pipes), 3)

    def test_an_explicit_device_is_never_rechecked(self):
        self.audio_player(FIRST, self.resolve)
        time.sleep(0.3)
        self.assertEqual((len(self.calls), len(self.pipes)), (1, 3))

    def test_a_failed_listing_does_not_tear_down_the_working_output(self):
        player, _, _ = self.audio_player("auto", self.resolve)
        self.pick = None
        before = len(self.calls)
        self.assertTrue(wait_for(lambda: len(self.calls) >= before + 3))
        self.assertEqual(len(self.pipes), 3)
        self.assertEqual(player.status()["audio"]["active"], FIRST)

    def test_a_pick_that_differs_for_one_check_only_rebuilds_nothing(self):
        def resolve(choice):
            self.calls.append(choice)
            return SECOND if len(self.calls) == 2 else FIRST

        player, _, _ = self.audio_player("auto", resolve)
        self.assertTrue(wait_for(lambda: len(self.calls) >= 5))
        self.assertEqual(len(self.pipes), 3)
        self.assertEqual(player.status()["audio"]["active"], FIRST)

    def test_no_check_runs_while_the_audio_output_is_retried_after_an_error(self):
        self.audio_start_fails = True
        player, _, _ = self.audio_player("auto", self.resolve)
        time.sleep(0.3)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(player.status()["audio"]["state"], "error")

if __name__ == "__main__":
    unittest.main()
