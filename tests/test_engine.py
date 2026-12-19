import importlib
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "player"))


class FakeBus:
    handler = None

    def set_sync_handler(self, handler, _data):
        self.handler = handler


class FakePipe:
    def __init__(self, desc):
        self.desc = desc
        self.bus = FakeBus()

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


class GLibError(Exception):
    pass


gst = types.SimpleNamespace(
    init=lambda _args: None,
    parse_launch=None,
    State=types.SimpleNamespace(PLAYING="PLAYING", NULL="NULL"),
    StateChangeReturn=types.SimpleNamespace(FAILURE="FAILURE", ASYNC="ASYNC"),
    MessageType=types.SimpleNamespace(ERROR="ERROR", WARNING="WARNING", EOS="EOS", STATE_CHANGED="STATE_CHANGED"),
    BusSyncReply=types.SimpleNamespace(DROP="DROP"),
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

    def player(self, save=lambda source: None):
        return engine.Player({"kind": "a"}, save, "display", lambda: None, lambda source: source["kind"], 60)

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
