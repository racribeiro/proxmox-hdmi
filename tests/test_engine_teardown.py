import threading
import time
import unittest
from unittest import mock

from test_engine import FakeBusMessage, FakeMessage, FakePad, FakePipe, PlayerHarness, engine, teardown, wait_for


class SourceTeardownTest(PlayerHarness):
    def hung_source(self):
        player = self.player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        source = self.pipes[1]
        source.null_gate = threading.Event()
        self.addCleanup(source.null_gate.set)
        source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["running"]))
        return player, source

    def test_a_switch_is_applied_while_the_old_source_hangs_on_teardown(self):
        player, source = self.hung_source()
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3), "new source not started while the old one tears down")
        self.assertEqual((self.pipes[2].states, source.states), (["PLAYING"], ["PLAYING"]))

    def test_the_old_sinks_are_stopped_before_the_next_source_starts(self):
        player, source = self.hung_source()
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        sinks = [source.elements["vsink"], source.elements["asink"]]
        self.assertEqual(([sink.states for sink in sinks], source.removed), ([["NULL"], ["NULL"]], sinks))

    def test_the_old_pipeline_is_set_to_null_once_it_stops_hanging(self):
        player, source = self.hung_source()
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        source.null_gate.set()
        self.assertTrue(wait_for(lambda: source.states == ["PLAYING", "NULL"]))

    def test_messages_from_a_detached_source_do_not_disturb_the_new_one(self):
        player, source = self.hung_source()
        stale = source.bus.handler
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertIsNone(source.bus.handler)
        stale(None, FakeBusMessage("ERROR"), None)
        stale(None, FakeBusMessage("EOS"), None)
        self.pipes[2].bus.handler(None, FakeMessage(self.pipes[2], "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["running"]))
        time.sleep(0.1)
        self.assertEqual((len(self.pipes), player.status()["restarts"]), (3, 0))

    def test_a_detached_source_gains_no_branch_from_a_late_pad(self):
        player = self.player(source={"kind": "a", "branches": {"video": "V", "audio": "A", "discard": "D"}})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        source = self.pipes[1]
        handler, args = source.elements["d"].handlers["pad-added"]
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        pad = FakePad("video/x-raw")
        handler(source.elements["d"], pad, *args)
        self.assertEqual((source.added, self.bins, pad.linked_to), ([], [], None))

    def test_a_slow_release_is_noted_in_the_status(self):
        with mock.patch.object(teardown, "RELEASE_WAIT_SECONDS", 0.05):
            player, source = self.hung_source()
            gate = threading.Event()
            self.addCleanup(gate.set)
            source.elements["asink"].set_state = lambda _state: gate.wait()
            player.set({"kind": "b"})
            self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertTrue(wait_for(lambda: teardown.SLOW_RELEASE_NOTE in player.status()["log"]))

    def test_close_returns_while_a_source_teardown_hangs(self):
        player, source = self.hung_source()
        started = time.monotonic()
        player.close(timeout=5)
        self.assertFalse(player.worker.is_alive())
        self.assertLess(time.monotonic() - started, 3)


class TeardownBoundTest(unittest.TestCase):
    def test_a_sink_already_dropped_from_the_pipeline_does_not_stop_the_pipeline_going_to_null(self):
        pipe = FakePipe("source")
        pipe.elements["vsink"].parent = None
        self.assertTrue(engine.Teardown().detach(pipe))
        self.assertTrue(wait_for(lambda: pipe.states == ["NULL"]))
        self.assertEqual(pipe.elements["vsink"].states, ["NULL"])


    def test_a_teardown_past_the_pending_limit_runs_in_place(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        tear = engine.Teardown()

        def hung():
            pipe = FakePipe("source")
            pipe.null_gate = gate
            return pipe

        for _ in range(teardown.MAX_PENDING):
            tear.detach(hung())
        caller = threading.Thread(target=tear.detach, args=(hung(),), daemon=True)
        caller.start()
        caller.join(0.3)
        self.assertTrue(caller.is_alive(), "teardown past the limit did not run on the caller")
        gate.set()
        caller.join(3)
        self.assertFalse(caller.is_alive())


if __name__ == "__main__":
    unittest.main()
