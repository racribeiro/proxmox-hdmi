import time
import unittest
from unittest import mock

from test_engine import FakeBusMessage, FakeMessage, PlayerHarness, engine, wait_for

TWO_TRACKS = {"kind": "yt name=d name=a "}


class Queue:
    def get_name(self):
        return "queue2-0"


class BufferingTest(PlayerHarness):
    def playing_source(self, source=None):
        player = self.player(source=source)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        source = self.pipes[1]
        source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["running"]))
        return player, source

    @staticmethod
    def buffering(pipe, src, percent):
        pipe.bus.handler(None, FakeBusMessage("BUFFERING", src=src, percent=percent), None)

    def settled(self, pipe, states):
        return wait_for(lambda: pipe.states == states)

    def test_source_pauses_while_buffering_and_plays_again_at_100(self):
        player, source = self.playing_source()
        queue = Queue()
        self.buffering(source, queue, 20)
        self.assertTrue(self.settled(source, ["PLAYING", "PAUSED"]))
        self.buffering(source, queue, 60)
        self.buffering(source, queue, 100)
        self.assertTrue(self.settled(source, ["PLAYING", "PAUSED", "PLAYING"]))
        self.assertTrue(player.status()["running"])
        log = player.status()["log"]
        self.assertEqual([line for line in log if "buffer" in line], ["source: buffering", "source: buffered, playing"])

    def test_two_decoders_resume_only_when_every_reporting_one_is_at_100(self):
        _player, source = self.playing_source(TWO_TRACKS)
        video, audio = Queue(), Queue()
        self.buffering(source, video, 30)
        self.buffering(source, audio, 100)
        self.buffering(source, video, 100)
        self.assertTrue(self.settled(source, ["PLAYING", "PAUSED", "PLAYING"]))

        self.buffering(source, video, 10)
        self.buffering(source, audio, 40)
        self.buffering(source, video, 100)
        self.assertTrue(self.settled(source, ["PLAYING", "PAUSED", "PLAYING", "PAUSED"]))
        time.sleep(0.1)
        self.assertEqual(source.states[-1], "PAUSED")
        self.buffering(source, audio, 100)
        self.assertTrue(self.settled(source, ["PLAYING", "PAUSED", "PLAYING", "PAUSED", "PLAYING"]))

    def test_a_live_pipeline_is_put_back_to_playing_and_never_paused_again(self):
        player, source = self.playing_source()
        source.pause_result = "NO_PREROLL"
        queue = Queue()
        self.buffering(source, queue, 0)
        self.assertTrue(self.settled(source, ["PLAYING", "PAUSED", "PLAYING"]))
        self.buffering(source, queue, 0)
        self.buffering(source, queue, 100)
        time.sleep(0.1)
        self.assertEqual(source.states, ["PLAYING", "PAUSED", "PLAYING"])
        self.assertFalse([line for line in player.status()["log"] if "buffer" in line])

    def test_buffering_from_a_replaced_source_pipeline_is_ignored(self):
        player, first = self.playing_source()
        stale = first.bus.handler
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        second = self.pipes[2]
        stale(None, FakeBusMessage("BUFFERING", src=Queue(), percent=0), None)
        time.sleep(0.1)
        self.assertEqual(second.states, ["PLAYING"])
        self.assertFalse([line for line in player.status()["log"] if "buffer" in line])

    def test_time_paused_for_buffering_does_not_count_as_stable_play(self):
        with mock.patch.object(engine, "STABLE_PLAY_SECONDS", 0.05):
            player = self.player(source={"kind": "yt"}, slow=lambda src: True, retry=0.01)
            for built in (2, 3):
                self.assertTrue(wait_for(lambda: len(self.pipes) == built))
                source = self.pipes[built - 1]
                source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
                if built == 3:
                    self.buffering(source, Queue(), 10)
                    self.assertTrue(self.settled(source, ["PLAYING", "PAUSED"]))
                    time.sleep(0.08)
                source.bus.handler(None, FakeBusMessage("ERROR"), None)
            waits = lambda: [line for line in player.status()["log"] if line.startswith("source: retrying in")]
            self.assertTrue(wait_for(lambda: len(waits()) >= 2))
            self.assertEqual(waits()[:2], ["source: retrying in 0.01 s", "source: retrying in 0.02 s"])

    def stalls(self, player):
        return [line for line in player.status()["log"] if line.startswith("source: stalled")]

    def test_a_pause_that_outlasts_the_stall_limit_stops_the_source_and_rebuilds_it(self):
        with mock.patch.object(engine, "STALL_SECONDS", 0.05):
            player, source = self.playing_source()
            player.retry_seconds = 0.05
            self.buffering(source, Queue(), 10)
            self.assertTrue(self.settled(source, ["PLAYING", "PAUSED"]))
            self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
            self.assertEqual(source.states[-1], "NULL")
            self.assertEqual(self.stalls(player), ["source: stalled while buffering for 0.05 s"])
            self.assertFalse(player.status()["running"])

    def test_a_resume_before_the_stall_limit_cancels_it(self):
        with mock.patch.object(engine, "STALL_SECONDS", 0.2):
            player, source = self.playing_source()
            queue = Queue()
            self.buffering(source, queue, 10)
            self.assertTrue(self.settled(source, ["PLAYING", "PAUSED"]))
            self.buffering(source, queue, 100)
            self.assertTrue(self.settled(source, ["PLAYING", "PAUSED", "PLAYING"]))
            time.sleep(0.4)
            self.assertEqual(len(self.pipes), 2)
            self.assertFalse(self.stalls(player))
            self.assertTrue(player.status()["running"])

    def test_consecutive_stalls_of_a_slow_source_back_off(self):
        with mock.patch.object(engine, "STALL_SECONDS", 0.03):
            player = self.player(source={"kind": "yt"}, slow=lambda src: True, retry=0.01)
            for built in (2, 3):
                self.assertTrue(wait_for(lambda: len(self.pipes) == built))
                source = self.pipes[built - 1]
                source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
                self.buffering(source, Queue(), 10)
            waits = lambda: [line for line in player.status()["log"] if line.startswith("source: retrying in")]
            self.assertTrue(wait_for(lambda: len(waits()) >= 2))
            self.assertEqual(waits()[:2], ["source: retrying in 0.01 s", "source: retrying in 0.02 s"])
