import threading
import time
import unittest
from unittest import mock

from test_engine import FakeBusMessage, FakeMessage, FakePad, PlayerHarness, engine, looping, wait_for

YOUTUBE = {"kind": "youtube", "url": "https://youtu.be/x"}


class SlowDescribeTest(PlayerHarness):
    def blocked_player(self, source=YOUTUBE, **kwargs):
        release = threading.Event()
        calls = []

        def describe(src):
            calls.append(src)
            if src["kind"] == "youtube":
                self.assertTrue(release.wait(5))
                return f"yt{len(calls)}", None
            return src["kind"], None

        player = self.player(source=source, describe=describe, slow=lambda src: src["kind"] == "youtube", **kwargs)
        return player, release, calls

    def test_a_lookup_runs_off_the_worker_which_keeps_serving_the_display_and_audio(self):
        player, release, _calls = self.blocked_player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 1))
        player.set_audio("hw:CARD=PCH,DEV=3")
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        self.assertEqual([p.desc for p in self.pipes], ["display", "audio-out"])
        self.assertIn("source: looking up the media address", player.status()["log"])
        release.set()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertEqual(self.pipes[2].desc, "yt1")

    def test_log_moves_past_the_lookup_once_the_media_address_is_found(self):
        player, release, _calls = self.blocked_player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 1))
        release.set()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        self.assertEqual(player.status()["log"][-1], "source: media address found, starting")

    def test_a_source_chosen_during_a_lookup_wins_over_the_late_result(self):
        player, release, _calls = self.blocked_player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 1))
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        release.set()
        self.assertFalse(wait_for(lambda: len(self.pipes) > 2))
        self.assertEqual([p.desc for p in self.pipes], ["display", "b"])

    def test_a_lookup_result_that_lands_before_the_new_source_wake_up_is_not_started(self):
        player, release, calls = self.blocked_player()
        self.assertTrue(wait_for(lambda: calls))
        real_put = player.events.put

        def lookups():
            return [t for t in threading.enumerate() if "_describe_later" in t.name]

        # The lookup thread has put its result once it has exited, so the result is queued ahead of
        # the wake-up that set() is about to send.
        def put(item):
            if item is None:
                release.set()
                self.assertTrue(wait_for(lambda: not lookups()))
            real_put(item)

        with mock.patch.object(player.events, "put", put):
            player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) >= 2))
        self.assertFalse(wait_for(lambda: len(self.pipes) > 2))
        self.assertEqual([p.desc for p in self.pipes], ["display", "b"])

    def test_every_retry_and_loop_rebuild_looks_the_media_up_again_but_a_seek_does_not(self):
        calls = []

        def describe(src):
            calls.append(src)
            return f"yt{len(calls)}", None

        with mock.patch.object(looping, "MIN_LOOP_SECONDS", 0):
            self.player(source={**YOUTUBE, "loop": True}, describe=describe, slow=lambda src: True, retry=0.02)
            self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
            self.pipes[1].bus.handler(None, FakeBusMessage("ERROR"), None)
            self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
            self.assertEqual(len(calls), 2)

            rebuilt = self.pipes[2]
            rebuilt.seekable = False
            rebuilt.bus.handler(None, FakeBusMessage("EOS"), None)
            self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
            self.assertEqual(len(calls), 3)

            seeking = self.pipes[3]
            seeking.bus.handler(None, FakeMessage(seeking, "PLAYING"), None)
            seeking.bus.handler(None, FakeBusMessage("EOS"), None)
            self.assertTrue(wait_for(lambda: seeking.seeks))
        self.assertEqual((len(calls), len(self.pipes)), (3, 4))

    def test_a_failed_lookup_is_logged_counted_and_retried(self):
        attempts = []

        def describe(src):
            attempts.append(src)
            if len(attempts) == 1:
                raise ValueError("YouTube URL could not be resolved: HTTP Error 429")
            return "yt", None

        player = self.player(source=YOUTUBE, describe=describe, slow=lambda src: True, retry=0.05)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        self.assertEqual(player.status()["restarts"], 1)
        self.assertIn("source: YouTube URL could not be resolved: HTTP Error 429", player.status()["log"])
        self.assertEqual(self.pipes[1].desc, "yt")

    def failing_lookups(self, retry=0.01):
        def describe(src):
            raise ValueError("HTTP Error 429")

        return self.player(source=YOUTUBE, describe=describe, slow=lambda src: src["kind"] == "youtube", retry=retry)

    @staticmethod
    def waits(player):
        return [line for line in player.status()["log"] if line.startswith("source: retrying in")]

    def test_consecutive_lookup_failures_double_the_wait_before_each_retry(self):
        player = self.failing_lookups()
        self.assertTrue(wait_for(lambda: len(self.waits(player)) >= 4))
        self.assertEqual(self.waits(player)[:4], [f"source: retrying in {s} s" for s in (0.01, 0.02, 0.04, 0.08)])

    def test_the_wait_keeps_doubling_for_a_source_that_fails_soon_after_it_starts_playing(self):
        player = self.player(source=YOUTUBE, describe=lambda src: "yt", slow=lambda src: True, retry=0.01)
        for built in (2, 3, 4):
            self.assertTrue(wait_for(lambda: len(self.pipes) == built))
            self.pipes[built - 1].bus.handler(None, FakeMessage(self.pipes[built - 1], "PLAYING"), None)
            self.pipes[built - 1].bus.handler(None, FakeBusMessage("ERROR"), None)
        self.assertTrue(wait_for(lambda: len(self.waits(player)) >= 3))
        self.assertEqual(self.waits(player)[:3], [f"source: retrying in {s} s" for s in (0.01, 0.02, 0.04)])

    def test_the_wait_starts_over_once_the_source_has_played_stably(self):
        failures = []

        def describe(src):
            if len(failures) < 2:
                failures.append(1)
                raise ValueError("HTTP Error 429")
            return "yt", None

        with mock.patch.object(engine, "STABLE_PLAY_SECONDS", 0.03):
            player = self.player(source=YOUTUBE, describe=describe, slow=lambda src: True, retry=0.01)
            self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
            self.assertEqual(self.waits(player), ["source: retrying in 0.01 s", "source: retrying in 0.02 s"])
            self.pipes[1].bus.handler(None, FakeMessage(self.pipes[1], "PLAYING"), None)
            self.assertTrue(wait_for(lambda: player.status()["running"]))
            time.sleep(0.05)
            self.pipes[1].bus.handler(None, FakeBusMessage("ERROR"), None)
            self.assertTrue(wait_for(lambda: len(self.waits(player)) == 3))
            self.assertEqual(self.waits(player)[2], "source: retrying in 0.01 s")

    def test_the_wait_starts_over_when_another_source_is_chosen(self):
        player = self.failing_lookups()
        self.assertTrue(wait_for(lambda: len(self.waits(player)) >= 3))
        player.set({"kind": "youtube", "url": "https://youtu.be/y"})
        self.assertTrue(wait_for(lambda: self.waits(player)))
        self.assertEqual(self.waits(player)[0], "source: retrying in 0.01 s")

    def test_a_source_that_is_not_slow_to_describe_keeps_the_fixed_retry_delay(self):
        def describe(src):
            raise ValueError("no such stream")

        player = self.player(source={"kind": "a"}, describe=describe, retry=0.01)
        self.assertTrue(wait_for(lambda: player.status()["restarts"] >= 4))
        self.assertEqual(self.waits(player), [])

    def test_separate_video_and_audio_decoders_share_one_set_of_branches(self):
        branches = {"video": "V", "audio": "A", "discard": "D"}
        self.player(source={"kind": "uridecodebin name=d uri=v uridecodebin name=a uri=a", "branches": branches})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        source = self.pipes[1]
        added = {}
        for name in ("d", "a"):
            handler, args = source.elements[name].handlers["pad-added"]
            added[name] = lambda pad, h=handler, a=args, n=name: h(source.elements[n], pad, *a)
        added["a"](FakePad("audio/x-raw"))
        added["d"](FakePad("video/x-raw"))
        added["d"](FakePad("audio/x-raw"))
        self.assertEqual([b.desc for b in self.bins], ["A", "V", "D"])


if __name__ == "__main__":
    unittest.main()
