import unittest
from unittest import mock

from test_engine import FakeBusMessage, FakeMessage, PlayerHarness, engine, wait_for


class Queue:
    def get_name(self):
        return "queue2-0"


QUEUE = Queue()


class MarkerTest(PlayerHarness):
    def playing_source(self, source=None, retry=60):
        player = self.player(source=source, retry=retry)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        source = self.pipes[1]
        source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["running"]))
        return player, self.pipes[0].elements["marker"].props, source

    @staticmethod
    def buffering(pipe, percent):
        pipe.bus.handler(None, FakeBusMessage("BUFFERING", src=QUEUE, percent=percent), None)

    def test_the_marker_shows_while_the_source_is_paused_and_hides_on_resume(self):
        _player, marker, source = self.playing_source()
        self.assertEqual(marker, {})
        self.buffering(source, 10)
        self.assertTrue(wait_for(lambda: marker.get("alpha") == 1.0))
        self.buffering(source, 100)
        self.assertTrue(wait_for(lambda: marker.get("alpha") == 0.0))

    def test_the_status_says_buffering_for_the_length_of_the_pause(self):
        player, _marker, source = self.playing_source()
        self.assertFalse(player.status()["buffering"])
        self.buffering(source, 10)
        self.assertTrue(wait_for(lambda: player.status()["buffering"]))
        self.buffering(source, 100)
        self.assertTrue(wait_for(lambda: not player.status()["buffering"]))

    def test_a_stall_hides_the_marker(self):
        with mock.patch.object(engine, "STALL_SECONDS", 0.05):
            _player, marker, source = self.playing_source()
            self.buffering(source, 10)
            self.assertTrue(wait_for(lambda: marker.get("alpha") == 1.0))
            self.assertTrue(wait_for(lambda: marker.get("alpha") == 0.0))
            self.assertTrue(wait_for(lambda: source.states[-1] == "NULL"))

    def test_a_source_error_while_paused_hides_the_marker(self):
        _player, marker, source = self.playing_source()
        self.buffering(source, 10)
        self.assertTrue(wait_for(lambda: marker.get("alpha") == 1.0))
        source.bus.handler(None, FakeBusMessage("ERROR"), None)
        self.assertTrue(wait_for(lambda: marker.get("alpha") == 0.0))

    def test_a_switch_hides_the_marker(self):
        player, marker, source = self.playing_source()
        self.buffering(source, 10)
        self.assertTrue(wait_for(lambda: marker.get("alpha") == 1.0))
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: marker.get("alpha") == 0.0))

    def test_a_live_pipeline_never_shows_the_marker(self):
        _player, marker, source = self.playing_source()
        source.pause_result = "NO_PREROLL"
        self.buffering(source, 0)
        self.assertTrue(wait_for(lambda: source.states == ["PLAYING", "PAUSED", "PLAYING"]))
        self.buffering(source, 100)
        self.assertEqual(marker, {})

    def test_a_display_rebuilt_during_a_pause_shows_the_marker_again(self):
        player, marker, source = self.playing_source(retry=0.01)
        self.buffering(source, 10)
        self.assertTrue(wait_for(lambda: marker.get("alpha") == 1.0))
        first = self.pipes[0]
        first.bus.handler(None, FakeBusMessage("ERROR"), None)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertTrue(wait_for(lambda: self.pipes[2].elements["marker"].props.get("alpha") == 1.0))
        self.buffering(source, 100)
        self.assertTrue(wait_for(lambda: self.pipes[2].elements["marker"].props.get("alpha") == 0.0))
