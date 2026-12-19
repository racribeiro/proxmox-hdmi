import importlib
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "player"))

import looping  # noqa: E402


class FakeBus:
    handler = None

    def set_sync_handler(self, handler, _data):
        self.handler = handler


class FakeQuery:
    seekable = None

    def parse_seeking(self):
        return "TIME", self.seekable, 0, -1


class FakePipe:
    def __init__(self, desc):
        self.desc = desc
        self.bus = FakeBus()
        self.seekable = True
        self.seeks = []

    def query(self, query):
        query.seekable = self.seekable
        return True

    def seek(self, *args):
        self.seeks.append(args)
        return True

    def get_bus(self):
        return self.bus

    def set_state(self, _state):
        return "ASYNC"


class FakeMessage:
    def __init__(self, src, new_state):
        self.type = "STATE_CHANGED"
        self.src = src
        self.new_state = new_state

    def parse_state_changed(self):
        return "READY", self.new_state, "VOID_PENDING"


class FakeBusMessage:
    def __init__(self, kind):
        self.type = kind
        self.src = types.SimpleNamespace(get_name=lambda: "element")

    def parse_error(self):
        return types.SimpleNamespace(message="boom"), None


class GLibError(Exception):
    pass


gst = types.SimpleNamespace(
    init=lambda _args: None,
    parse_launch=None,
    State=types.SimpleNamespace(PLAYING="PLAYING", NULL="NULL"),
    StateChangeReturn=types.SimpleNamespace(FAILURE="FAILURE", ASYNC="ASYNC"),
    MessageType=types.SimpleNamespace(ERROR="ERROR", WARNING="WARNING", EOS="EOS", STATE_CHANGED="STATE_CHANGED"),
    BusSyncReply=types.SimpleNamespace(DROP="DROP"),
    Format=types.SimpleNamespace(TIME="TIME"),
    SeekFlags=types.SimpleNamespace(FLUSH=1, KEY_UNIT=4),
    SeekType=types.SimpleNamespace(SET="SET", NONE="NONE"),
    Query=types.SimpleNamespace(new_seeking=lambda _format: FakeQuery()),
)
fake_gi = types.ModuleType("gi")
fake_gi.require_version = lambda *_args: None
fake_repository = types.ModuleType("gi.repository")
fake_repository.GLib = types.SimpleNamespace(Error=GLibError)
fake_repository.Gst = gst

with mock.patch.dict(sys.modules, {"gi": fake_gi, "gi.repository": fake_repository}):
    engine = importlib.import_module("engine")


def wait_for(condition):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def running_after_a_pause(player):
    time.sleep(0.1)
    return player.status()["running"]


class PlayerTest(unittest.TestCase):
    def setUp(self):
        self.pipes = []

        def parse_launch(desc):
            pipe = FakePipe(desc)
            self.pipes.append(pipe)
            return pipe

        patcher = mock.patch.object(engine.Gst, "parse_launch", parse_launch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def player(self, save=lambda source: None, source=None):
        return engine.Player(source or {"kind": "a"}, save, "display", lambda: None, lambda source: source["kind"], 60)

    def looping_player(self):
        player = self.player(source={"kind": "a", "loop": True})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        source = self.pipes[1]
        source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["running"]))
        return player, source

    def test_running_waits_for_the_source_pipeline_to_reach_playing(self):
        player = self.player()
        pipes = self.pipes
        self.assertTrue(wait_for(lambda: len(pipes) == 2))
        display, first = pipes
        self.assertFalse(player.status()["running"])

        first.bus.handler(None, FakeMessage(object(), "PLAYING"), None)
        self.assertFalse(running_after_a_pause(player))

        first.bus.handler(None, FakeMessage(first, "PAUSED"), None)
        self.assertFalse(running_after_a_pause(player))

        stale = first.bus.handler
        player.set({"kind": "b"})
        self.assertTrue(wait_for(lambda: len(pipes) == 3))
        stale(None, FakeMessage(first, "PLAYING"), None)
        self.assertFalse(running_after_a_pause(player))

        pipes[2].bus.handler(None, FakeMessage(pipes[2], "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["running"]))

    def test_end_of_a_looping_source_seeks_to_the_start_and_keeps_it_running(self):
        with mock.patch.object(looping, "MIN_LOOP_SECONDS", 0):
            player, source = self.looping_player()
            source.bus.handler(None, FakeBusMessage("EOS"), None)
            self.assertTrue(wait_for(lambda: source.seeks))
        self.assertTrue(running_after_a_pause(player))
        self.assertEqual((player.status()["restarts"], len(self.pipes), len(source.seeks)), (0, 2, 1))

    def test_looping_source_that_cannot_seek_is_rebuilt_at_once_without_a_restart(self):
        with mock.patch.object(looping, "MIN_LOOP_SECONDS", 0):
            player, source = self.looping_player()
            source.seekable = False
            source.bus.handler(None, FakeBusMessage("EOS"), None)
            self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertEqual((player.status()["restarts"], source.seeks), (0, []))
        self.assertFalse(player.status()["running"])

    def test_error_soon_after_our_seek_rebuilds_the_source_at_once(self):
        with mock.patch.object(looping, "MIN_LOOP_SECONDS", 0):
            player, source = self.looping_player()
            source.bus.handler(None, FakeBusMessage("EOS"), None)
            self.assertTrue(wait_for(lambda: source.seeks))
        source.bus.handler(None, FakeBusMessage("ERROR"), None)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        self.assertEqual(player.status()["restarts"], 0)

    def test_looping_source_that_ends_right_after_starting_takes_the_retry_path(self):
        player, source = self.looping_player()
        source.bus.handler(None, FakeBusMessage("EOS"), None)
        self.assertTrue(wait_for(lambda: player.status()["restarts"] == 1))
        self.assertEqual((source.seeks, len(self.pipes)), ([], 2))
        self.assertFalse(player.status()["running"])

    def test_failed_save_leaves_the_wanted_source_unchanged(self):
        def save(source):
            raise OSError("disk full")

        player = self.player(save)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        with self.assertRaises(OSError):
            player.set({"kind": "b"})
        self.assertEqual(player.status()["source"], {"kind": "a"})
        self.assertEqual(player.generation, 0)

    def test_worker_that_dies_takes_the_process_down(self):
        exited = threading.Event()
        with mock.patch.object(engine.Player, "_run", side_effect=RuntimeError("boom")), \
                mock.patch("os._exit", side_effect=lambda code: exited.set()) as exit_:
            self.player()
            self.assertTrue(exited.wait(3))
        exit_.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
