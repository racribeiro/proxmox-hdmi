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


class FakeElement:
    def __init__(self):
        self.props = {}
        self.handlers = {}
        self.states = []
        self.parent = None

    def connect(self, signal, handler, *args):
        self.handlers[signal] = (handler, args)

    def set_property(self, name, value):
        self.props[name] = value

    def set_state(self, state):
        self.states.append(state)

    def get_parent(self):
        return self.parent


class FakePipe:
    def __init__(self, desc):
        self.desc = desc
        self.bus = FakeBus()
        self.seekable = True
        self.seeks = []
        self.elements = {
            "d": FakeElement(), "out": FakeElement(), "marker": FakeElement(),
            "vsink": FakeElement(), "asink": FakeElement(), "vol": FakeElement(),
        }
        for name in ("vsink", "asink"):
            self.elements[name].parent = self
        if "name=a " in desc:
            self.elements["a"] = FakeElement()
        self.added = []
        self.removed = []
        self.states = []
        self.start_result = "ASYNC"
        self.pause_result = "SUCCESS"
        self.device_at_start = None
        self.volume_at_start = None
        self.mute_at_start = None
        self.null_gate = None

    created = []

    @staticmethod
    def new(_name):
        FakePipe.created.append(FakePipe("wrapper"))
        return FakePipe.created[-1]

    def get_by_name(self, name):
        return self.elements.get(name)

    def add(self, element):
        self.added.append(element)

    def remove(self, element):
        self.removed.append(element)

    def query(self, query):
        query.seekable = self.seekable
        return True

    def seek(self, *args):
        self.seeks.append(args)
        return True

    def get_bus(self):
        return self.bus

    def set_state(self, state):
        if state == "NULL" and self.null_gate:
            self.null_gate.wait()
        self.states.append(state)
        if state == "PLAYING":
            self.device_at_start = self.elements["out"].props.get("device")
            self.volume_at_start = self.elements["vol"].props.get("volume")
            self.mute_at_start = self.elements["vol"].props.get("mute")
        if state == "PAUSED":
            return self.pause_result
        return self.start_result if state == "PLAYING" else "SUCCESS"


class FakeBin:
    def __init__(self, desc):
        self.desc = desc
        self.synced = False
        self.states = []
        self.sink = FakePad(None)

    def set_state(self, state):
        self.states.append(state)

    def sync_state_with_parent(self):
        self.synced = True

    def get_static_pad(self, _name):
        return self.sink


class FakePad:
    def __init__(self, caps_name, link_result="OK"):
        self.caps_name = caps_name
        self.link_result = link_result
        self.linked_to = None

    def get_current_caps(self):
        structure = types.SimpleNamespace(get_name=lambda: self.caps_name)
        return types.SimpleNamespace(get_structure=lambda _i: structure)

    def link(self, other):
        self.linked_to = other
        return self.link_result


class FakeMessage:
    def __init__(self, src, new_state):
        self.type = "STATE_CHANGED"
        self.src = src
        self.new_state = new_state

    def parse_state_changed(self):
        return "READY", self.new_state, "VOID_PENDING"


class FakeBusMessage:
    def __init__(self, kind, text="boom", src=None, percent=None):
        self.type = kind
        self.text = text
        self.percent = percent
        self.src = src or types.SimpleNamespace(get_name=lambda: "element")

    def parse_error(self):
        return types.SimpleNamespace(message=self.text), None

    def parse_buffering(self):
        return self.percent


class GLibError(Exception):
    pass


gst = types.SimpleNamespace(
    init=lambda _args: None,
    parse_launch=None,
    parse_bin_from_description=None,
    Pipeline=FakePipe,
    PadLinkReturn=types.SimpleNamespace(OK="OK", NOFORMAT="NOFORMAT"),
    State=types.SimpleNamespace(PLAYING="PLAYING", PAUSED="PAUSED", NULL="NULL"),
    StateChangeReturn=types.SimpleNamespace(
        FAILURE="FAILURE", ASYNC="ASYNC", SUCCESS="SUCCESS", NO_PREROLL="NO_PREROLL"
    ),
    MessageType=types.SimpleNamespace(
        ERROR="ERROR", WARNING="WARNING", EOS="EOS", STATE_CHANGED="STATE_CHANGED", BUFFERING="BUFFERING"
    ),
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
    teardown = importlib.import_module("teardown")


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


class PlayerHarness(unittest.TestCase):
    def setUp(self):
        self.pipes = []

        def parse_launch(desc):
            pipe = FakePipe(desc)
            if desc == "lone":
                return lone
            if desc == "audio-out" and self.audio_start_fails:
                pipe.start_result = "FAILURE"
            self.pipes.append(pipe)
            return pipe

        self.bins = []
        lone = FakeElement()
        FakePipe.created = []

        def parse_bin(desc, _ghost):
            self.bins.append(FakeBin(desc))
            return self.bins[-1]

        for name, fake in (("parse_launch", parse_launch), ("parse_bin_from_description", parse_bin)):
            patcher = mock.patch.object(engine.Gst, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.saved_audio = []
        self.saved_volumes = []
        self.saved_mutes = []
        self.audio_start_fails = False

    def save_audio(self, choice, volume, mute):
        self.saved_audio.append(choice)
        self.saved_volumes.append(volume)
        self.saved_mutes.append(mute)

    def player(self, save=lambda source: None, source=None, audio="none", resolve=lambda choice: choice, retry=60,
               describe=lambda source: (source["kind"], source.get("branches")), slow=lambda source: False, volume=100, mute=False):
        player = engine.Player(
            source or {"kind": "a"}, save, "display", lambda: None, describe, retry,
            audio, self.save_audio, "audio-out", resolve, slow, volume, mute,
        )
        # Runs before the Gst patches are undone, so the worker never sees the unpatched fakes.
        self.addCleanup(self.close, player)
        return player

    def close(self, player):
        player.close(timeout=5)
        self.assertFalse(player.worker.is_alive(), "player worker still running 5s after close()")

    def audio_player(self, audio="hw:CARD=PCH,DEV=3", resolve=lambda choice: choice, retry=60):
        player = self.player(audio=audio, resolve=resolve, retry=retry)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 3))
        return player, self.pipes[1], self.pipes[2]

    def looping_player(self):
        player = self.player(source={"kind": "a", "loop": True})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        source = self.pipes[1]
        source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["running"]))
        return player, source


class PlayerTest(PlayerHarness):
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

    def test_status_is_not_blocked_while_the_state_is_being_saved(self):
        saving, release = threading.Event(), threading.Event()

        def save(source):
            saving.set()
            release.wait(3)

        player = self.player(save)
        setter = threading.Thread(target=player.set, args=({"kind": "b"},))
        setter.start()
        self.addCleanup(setter.join)
        self.addCleanup(release.set)
        self.assertTrue(saving.wait(3))
        status = []
        reader = threading.Thread(target=lambda: status.append(player.status()))
        reader.start()
        reader.join(1)
        self.assertFalse(reader.is_alive())
        self.assertEqual(status[0]["source"], {"kind": "a"})

    def test_status_is_not_blocked_while_the_audio_choice_is_being_saved(self):
        saving, release = threading.Event(), threading.Event()

        def save_audio(choice, volume, mute):
            saving.set()
            release.wait(3)

        player = self.player()
        player.save_audio = save_audio
        setter = threading.Thread(target=player.set_audio, args=("auto",))
        setter.start()
        self.addCleanup(setter.join)
        self.addCleanup(release.set)
        self.assertTrue(saving.wait(3))
        reader = threading.Thread(target=player.status)
        reader.start()
        reader.join(1)
        self.assertFalse(reader.is_alive())

    def test_since_is_kept_across_a_loop_seek_and_cleared_after_a_source_error(self):
        with mock.patch.object(looping, "MIN_LOOP_SECONDS", 0):
            player, source = self.looping_player()
            since = player.status()["since"]
            self.assertIsNotNone(since)
            source.bus.handler(None, FakeBusMessage("EOS"), None)
            self.assertTrue(wait_for(lambda: source.seeks))
            source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
            self.assertTrue(running_after_a_pause(player))
            self.assertEqual(player.status()["since"], since)
        source.bus.handler(None, FakeBusMessage("ERROR"), None)
        self.assertTrue(wait_for(lambda: not player.status()["running"]))
        self.assertIsNone(player.status()["since"])

    def test_since_is_unset_until_the_source_is_playing(self):
        player = self.player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        self.assertIsNone(player.status()["since"])
        self.pipes[1].bus.handler(None, FakeMessage(self.pipes[1], "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["since"] is not None))

    def test_log_says_playing_once_the_source_is_up(self):
        player = self.player()
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        self.pipes[1].bus.handler(None, FakeMessage(self.pipes[1], "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["log"][-1:] == ["source: playing"]))

    def test_audio_device_is_set_as_a_property_before_the_pipeline_starts(self):
        player, _source, audio = self.audio_player(audio="auto", resolve=lambda choice: "hw:CARD=PCH,DEV=3")
        self.assertEqual((audio.device_at_start, audio.desc), ("hw:CARD=PCH,DEV=3", "audio-out"))
        self.assertEqual(player.status()["audio"], {
            "selected": "auto", "active": "hw:CARD=PCH,DEV=3", "state": "starting", "error": None, "volume": 100, "mute": False,
        })
        audio.bus.handler(None, FakeMessage(audio, "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["audio"]["state"] == "playing"))

    def test_audio_choice_none_builds_no_audio_pipeline(self):
        player = self.player(audio="none")
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        self.assertEqual(player.status()["audio"], {"selected": "none", "active": None, "state": "off", "error": None, "volume": 100, "mute": False})

    def test_auto_without_a_device_builds_no_audio_pipeline_and_says_so(self):
        player = self.player(audio="auto", resolve=lambda choice: None)
        self.assertTrue(wait_for(lambda: player.status()["audio"]["state"] == "no-device"))
        self.assertEqual(len(self.pipes), 2)

    def test_changing_the_audio_device_rebuilds_only_the_audio_pipeline(self):
        player, source, audio = self.audio_player()
        player.set_audio("hw:CARD=NVidia,DEV=3")
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual((self.pipes[3].device_at_start, self.saved_audio), ("hw:CARD=NVidia,DEV=3", ["hw:CARD=NVidia,DEV=3"]))
        self.assertEqual((audio.states[-1], source.states), ("NULL", ["PLAYING"]))
        self.assertEqual(player.status()["audio"]["selected"], "hw:CARD=NVidia,DEV=3")

    def test_switching_audio_to_none_stops_the_audio_pipeline_only(self):
        player, source, audio = self.audio_player()
        player.set_audio("none")
        self.assertTrue(wait_for(lambda: audio.states[-1] == "NULL"))
        self.assertTrue(wait_for(lambda: player.status()["audio"]["state"] == "off"))
        self.assertEqual((len(self.pipes), source.states), (3, ["PLAYING"]))

    def test_audio_error_leaves_the_source_alone_and_rebuilds_audio_after_the_retry_delay(self):
        player, source, audio = self.audio_player(retry=0.05)
        source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
        audio.bus.handler(None, FakeBusMessage("ERROR", "no such device"), None)
        self.assertTrue(wait_for(lambda: len(self.pipes) == 4))
        self.assertEqual((audio.states[-1], source.states, player.status()["restarts"]), ("NULL", ["PLAYING"], 0))
        self.assertIn("audio error: element: no such device", player.status()["audio"]["error"])
        self.assertTrue(player.status()["running"])

    def test_audio_that_cannot_start_is_an_error_state_with_the_source_running(self):
        self.audio_start_fails = True
        player = self.player(audio="hw:CARD=PCH,DEV=3", retry=60)
        self.assertTrue(wait_for(lambda: player.status()["audio"]["state"] == "error"))
        source = self.pipes[1]
        source.bus.handler(None, FakeMessage(source, "PLAYING"), None)
        self.assertTrue(wait_for(lambda: player.status()["running"]))
        self.assertEqual(player.status()["audio"]["error"], "audio: could not start")

    def test_the_same_audio_error_is_logged_once_however_often_it_repeats(self):
        player, _source, audio = self.audio_player(retry=0.02)
        for _ in range(3):
            self.assertTrue(wait_for(lambda: self.pipes[-1].states and self.pipes[-1].states[-1] == "PLAYING"))
            self.pipes[-1].bus.handler(None, FakeBusMessage("ERROR", "busy"), None)
            count = len(self.pipes)
            self.assertTrue(wait_for(lambda: len(self.pipes) == count + 1))
        self.assertEqual([line for line in player.status()["log"] if "busy" in line], ["audio error: element: busy"])

    def test_a_lone_element_description_is_wrapped_in_a_pipeline_before_it_plays(self):
        player = self.player(source={"kind": "lone"})
        self.assertTrue(wait_for(lambda: len(FakePipe.created) == 1))
        wrapper = FakePipe.created[0]
        self.assertEqual((len(wrapper.added), wrapper.states), (1, ["PLAYING"]))

    def pad_player(self):
        player = self.player(source={"kind": "a", "branches": {"video": "V", "audio": "A", "discard": "D"}})
        self.assertTrue(wait_for(lambda: len(self.pipes) == 2))
        source = self.pipes[1]
        handler, args = source.elements["d"].handlers["pad-added"]
        return player, source, lambda pad: handler(source.elements["d"], pad, *args)

    def test_each_media_kind_is_linked_once_and_extra_pads_are_discarded(self):
        _player, source, pad_added = self.pad_player()
        pads = [FakePad(name) for name in ("video/x-raw", "audio/x-raw", "video/x-raw", "text/x-raw")]
        for pad in pads:
            pad_added(pad)
        self.assertEqual([b.desc for b in self.bins], ["V", "A", "D", "D"])
        self.assertTrue(all(b.synced for b in self.bins))
        self.assertEqual(source.added, self.bins)
        self.assertTrue(all(pad.linked_to is b.sink for pad, b in zip(pads, self.bins)))

    def test_a_video_only_stream_links_no_audio_branch(self):
        _player, _source, pad_added = self.pad_player()
        pad_added(FakePad("video/x-raw"))
        self.assertEqual([b.desc for b in self.bins], ["V"])

    def test_a_pad_that_fails_to_link_is_logged_and_does_not_raise(self):
        player, source, pad_added = self.pad_player()
        pad_added(FakePad("video/x-raw", link_result="NOFORMAT"))
        self.assertIn("source: could not link video pad (video/x-raw): NOFORMAT", player.status()["log"])
        self.assertEqual((source.removed, self.bins[0].states), (self.bins, ["NULL"]))
        pad_added(FakePad("video/x-raw"))
        self.assertEqual([b.desc for b in self.bins], ["V", "V"])
        with mock.patch.object(engine.Gst, "parse_bin_from_description", side_effect=engine.GLib.Error("bad branch")):
            pad_added(FakePad("audio/x-raw"))
        self.assertIn("source: could not link a pad: bad branch", player.status()["log"])

    def test_a_bin_whose_sync_raises_is_removed_once(self):
        _player, source, pad_added = self.pad_player()
        with mock.patch.object(FakeBin, "sync_state_with_parent", side_effect=RuntimeError("boom")):
            pad_added(FakePad("video/x-raw"))
        self.assertEqual(source.removed, self.bins)

    def test_a_failed_link_does_not_mark_the_branch_linked(self):
        player, source, pad_added = self.pad_player()
        pad_added(FakePad("video/x-raw", link_result="NOFORMAT"))
        pad_added(FakePad("video/x-raw"))
        self.assertEqual([b.desc for b in self.bins], ["V", "V"])
        self.assertEqual(source.removed, self.bins[:1])

    def test_set_audio_shows_the_immediate_state(self):
        player = self.player(audio="hw:CARD=PCH,DEV=3")
        player.set_audio("none")
        self.assertEqual(player.status()["audio"]["state"], "off")
        player.set_audio("auto")
        self.assertEqual(player.status()["audio"]["state"], "starting")

    def test_initial_audio_state_is_known_before_the_worker_runs(self):
        with mock.patch.object(engine.Player, "_run"):
            off = self.player(audio="none")
            starting = self.player(audio="auto")
        self.assertEqual((off.status()["audio"]["state"], starting.status()["audio"]["state"]), ("off", "starting"))

    def test_close_stops_every_pipeline_and_ends_the_worker(self):
        player, _source, _audio = self.audio_player()
        player.close(timeout=5)
        self.assertFalse(player.worker.is_alive())
        self.assertEqual([pipe.states[-1] for pipe in self.pipes], ["NULL", "NULL", "NULL"])

    def test_worker_that_dies_takes_the_process_down(self):
        exited = threading.Event()
        with mock.patch.object(engine.Player, "_run", side_effect=RuntimeError("boom")), \
                mock.patch("os._exit", side_effect=lambda code: exited.set()) as exit_:
            self.player()
            self.assertTrue(exited.wait(3))
        exit_.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
