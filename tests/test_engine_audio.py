import contextlib
import io
import threading
import unittest

from test_engine import FakeBusMessage, PlayerHarness, wait_for

AUTO_DEVICE = "hw:CARD=PCH,DEV=3"


class AudioLogTest(PlayerHarness):
    def test_the_started_audio_device_is_printed_to_the_log(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.player(audio=AUTO_DEVICE)
            self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
            self.assertTrue(wait_for(lambda: "audio output:" in out.getvalue()))
        self.assertIn(f"audio output: {AUTO_DEVICE}", out.getvalue())


class VolumeTest(PlayerHarness):
    def test_the_saved_volume_is_set_on_the_audio_pipeline_before_it_plays(self):
        player = self.player(audio=AUTO_DEVICE, volume=30)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertEqual(self.pipes[2].volume_at_start, 0.3)
        self.assertEqual(player.status()["audio"]["volume"], 30)

    def test_a_volume_change_applies_to_the_running_pipeline_and_is_saved(self):
        player, _, audio = self.audio_player()
        player.set_audio(volume=40)
        self.assertTrue(wait_for(lambda: audio.elements["vol"].props.get("volume") == 0.4))
        self.assertEqual((len(self.pipes), self.saved_volumes, self.saved_audio), (3, [40], [AUTO_DEVICE]))
        self.assertEqual(player.status()["audio"]["volume"], 40)

    def test_the_volume_survives_a_device_switch(self):
        player, _, _ = self.audio_player()
        player.set_audio(volume=55)
        player.set_audio("hw:CARD=NVidia,DEV=3")
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual(self.pipes[3].volume_at_start, 0.55)
        self.assertEqual(self.saved_volumes[-1], 55)

    def test_the_volume_survives_a_rebuild_after_an_audio_error(self):
        player, _, audio = self.audio_player(retry=0.05)
        player.set_audio(volume=20)
        audio.bus.handler(None, FakeBusMessage("ERROR"), None)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual(self.pipes[3].volume_at_start, 0.2)


class MuteTest(PlayerHarness):
    def test_the_saved_mute_is_set_on_the_audio_pipeline_before_it_plays(self):
        player = self.player(audio=AUTO_DEVICE, volume=30, mute=True)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertEqual((self.pipes[2].mute_at_start, self.pipes[2].volume_at_start), (True, 0.3))
        self.assertEqual(player.status()["audio"]["mute"], True)

    def test_a_mute_toggle_applies_to_the_running_pipeline_without_touching_the_volume_and_is_saved(self):
        player, _, audio = self.audio_player()
        player.set_audio(volume=40)
        player.set_audio(mute=True)
        self.assertTrue(wait_for(lambda: audio.elements["vol"].props.get("mute") is True))
        self.assertEqual(audio.elements["vol"].props.get("volume"), 0.4)
        self.assertEqual((len(self.pipes), self.saved_mutes, self.saved_volumes), (3, [False, True], [40, 40]))
        player.set_audio(mute=False)
        self.assertTrue(wait_for(lambda: audio.elements["vol"].props.get("mute") is False))
        self.assertEqual(audio.elements["vol"].props.get("volume"), 0.4)

    def test_the_mute_survives_a_device_switch(self):
        player, _, _ = self.audio_player()
        player.set_audio(mute=True)
        player.set_audio("hw:CARD=NVidia,DEV=3")
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual(self.pipes[3].mute_at_start, True)
        self.assertEqual(self.saved_mutes[-1], True)

    def test_the_mute_survives_a_rebuild_after_an_audio_error(self):
        player, _, audio = self.audio_player(retry=0.05)
        player.set_audio(mute=True)
        audio.bus.handler(None, FakeBusMessage("ERROR"), None)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual(self.pipes[3].mute_at_start, True)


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
