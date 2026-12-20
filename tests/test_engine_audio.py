import threading
import unittest

from test_engine import PlayerHarness, wait_for

AUTO_DEVICE = "hw:CARD=PCH,DEV=3"


class SlowResolveTest(PlayerHarness):
    def blocked_player(self, **kwargs):
        release = threading.Event()

        def resolve(choice):
            if choice == "auto":
                release.wait(5)
                return AUTO_DEVICE
            return choice

        player = self.player(audio="auto", resolve=resolve, **kwargs)
        self.addCleanup(release.set)
        return player, release

    def test_a_source_switch_is_applied_while_the_audio_device_is_being_resolved(self):
        player, release = self.blocked_player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertEqual([p.desc for p in self.pipes], ["display", "a", "b"])
        self.assertEqual(player.status()["audio"]["state"], "starting")
        release.set()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual((self.pipes[3].desc, self.pipes[3].device_at_start), ("audio-out", AUTO_DEVICE))

    def test_a_resolution_that_lands_after_the_choice_changed_is_discarded(self):
        player, release = self.blocked_player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        player.set_audio("hw:CARD=NVidia,DEV=3")
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        release.set()
        self.assertFalse(wait_for(lambda: len(self.pipes) > 3))
        self.assertEqual(self.pipes[2].device_at_start, "hw:CARD=NVidia,DEV=3")
        self.assertEqual(player.status()["audio"]["active"], "hw:CARD=NVidia,DEV=3")

    def test_a_failed_resolution_is_an_audio_error_that_is_retried(self):
        calls = []

        def resolve(choice):
            calls.append(choice)
            if len(calls) == 1:
                raise OSError("aplay: permission denied")
            return AUTO_DEVICE

        player = self.player(audio="auto", resolve=resolve, retry=0.05)
        self.assertTrue(wait_for(lambda: player.status()["audio"]["error"] == "audio: aplay: permission denied"))
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertEqual((len(calls), self.pipes[2].device_at_start), (2, AUTO_DEVICE))

    def test_the_old_device_is_not_reported_active_while_the_new_choice_resolves(self):
        player, release = self.blocked_player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        release.set()
        self.assertTrue(wait_for(lambda: player.status()["audio"]["active"] == AUTO_DEVICE))
        release.clear()
        player.set_audio("auto")
        self.assertTrue(wait_for(lambda: player.status()["audio"]["active"] is None))
        self.assertEqual(len(self.pipes), 3)
