import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_server  # noqa: E402

server = test_server.server
DEVICE = test_server.DEVICE


class FakeAudioPlayer:
    def __init__(self, fail=None):
        self.choice = "auto"
        self.volume = 100
        self.mute = False
        self.saves = 0
        self.state = "playing"
        self.fail = fail

    def set_audio(self, choice=None, volume=None, mute=None):
        if self.fail:
            raise self.fail
        self.choice = self.choice if choice is None else choice
        self.volume = self.volume if volume is None else volume
        self.mute = self.mute if mute is None else mute
        self.state = "off" if self.choice == "none" else "starting"
        self.saves += 1
        server.save_audio(self.choice, self.volume, self.mute)

    def status(self):
        return {"audio": {"selected": self.choice, "active": "hw:CARD=PCH,DEV=3", "state": self.state, "error": None, "volume": self.volume, "mute": self.mute}}


class AudioApiTest(test_server.ApiTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audio_file = Path(tmp.name) / "audio.json"
        self.player = FakeAudioPlayer()
        for target, value in (("AUDIO_FILE", self.audio_file), ("player", self.player),
                              ("list_devices", lambda: ([DEVICE], None))):
            patcher = mock.patch.object(server, target, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_get_reports_the_choice_the_default_and_the_enumerated_devices(self):
        self.assertEqual(self.call("GET", "/api/audio"), (200, {
            "selected": "auto", "active": "hw:CARD=PCH,DEV=3", "state": "playing", "error": None,
            "volume": 100, "mute": False, "default": "auto", "devices": [DEVICE], "enumeration_error": None,
        }))

    def test_put_applies_and_persists_the_choice(self):
        status, body = self.call("PUT", "/api/audio", {"device": "hw:CARD=PCH,DEV=3"})
        self.assertEqual((status, body["selected"]), (200, "hw:CARD=PCH,DEV=3"))
        self.assertEqual(server.load_audio(), "hw:CARD=PCH,DEV=3")
        self.assertEqual(self.audio_file.stat().st_mode & 0o777, 0o600)

    def test_put_volume_applies_and_persists_it_without_touching_the_device(self):
        status, body = self.call("PUT", "/api/audio", {"volume": 35})
        self.assertEqual((status, body["volume"], body["selected"]), (200, 35, "auto"))
        self.assertEqual((server.load_volume(), server.load_audio()), (35, "auto"))

    def test_put_with_a_device_and_a_volume_saves_once(self):
        status, body = self.call("PUT", "/api/audio", {"device": "none", "volume": 10})
        self.assertEqual((status, body["selected"], body["volume"], self.player.saves), (200, "none", 10, 1))

    def test_a_missing_or_old_audio_file_gives_full_volume(self):
        self.assertEqual(server.load_volume(), 100)
        self.audio_file.write_text('{"device": "none"}')
        self.assertEqual(server.load_volume(), 100)

    def test_put_with_a_volume_that_is_not_an_integer_from_0_to_100_is_400_and_changes_nothing(self):
        for volume in (-1, 101, 50.5, "50", True, None):
            status, reply = self.call("PUT", "/api/audio", {"volume": volume})
            self.assertEqual(status, 400, volume)
            self.assertIn("error", reply)
        self.assertEqual((self.player.volume, self.audio_file.exists()), (100, False))

    def test_put_mute_applies_and_persists_it_without_touching_the_device_or_volume(self):
        self.call("PUT", "/api/audio", {"volume": 35})
        status, body = self.call("PUT", "/api/audio", {"mute": True})
        self.assertEqual((status, body["mute"], body["volume"], body["selected"]), (200, True, 35, "auto"))
        self.assertEqual((server.load_mute(), server.load_volume(), server.load_audio()), (True, 35, "auto"))

    def test_put_with_a_device_a_volume_and_a_mute_saves_once(self):
        status, body = self.call("PUT", "/api/audio", {"device": "none", "volume": 10, "mute": True})
        self.assertEqual((status, body["selected"], body["volume"], body["mute"], self.player.saves), (200, "none", 10, True, 1))

    def test_a_missing_old_or_bad_audio_file_is_not_muted(self):
        self.assertIs(server.load_mute(), False)
        for text in ('{"device": "none"}', '{"device": "none", "mute": 1}', '{"mute": "true"}', '{"mute": null}', "[]", "5"):
            self.audio_file.write_text(text)
            self.assertIs(server.load_mute(), False, text)

    def test_put_with_a_mute_that_is_not_a_bool_is_400_and_changes_nothing(self):
        for mute in (1, 0, "true", None, [True]):
            status, reply = self.call("PUT", "/api/audio", {"mute": mute})
            self.assertEqual(status, 400, mute)
            self.assertIn("error", reply)
        status, _ = self.call("PUT", "/api/audio", {"device": "none", "mute": 1})
        self.assertEqual(status, 400)
        self.assertEqual((self.player.mute, self.player.choice, self.player.saves, self.audio_file.exists()), (False, "auto", 0, False))

    def test_put_without_a_device_a_volume_or_a_mute_is_400(self):
        self.assertEqual(self.call("PUT", "/api/audio", {})[0], 400)

    def test_put_none_replies_with_state_off(self):
        status, body = self.call("PUT", "/api/audio", {"device": "none"})
        self.assertEqual((status, body["state"]), (200, "off"))

    def test_put_accepts_a_device_that_is_not_listed_right_now(self):
        self.assertEqual(self.call("PUT", "/api/audio", {"device": "hw:CARD=Unplugged,DEV=3"})[0], 200)

    def test_put_with_an_unsafe_or_malformed_device_is_400_and_changes_nothing(self):
        for body in [{"device": "file:'/x'"}, {"device": "hw:0,3 ! fakesink"}, {"device": 5}, {}, [], b"{"]:
            status, reply = self.call("PUT", "/api/audio", body)
            self.assertEqual(status, 400, body)
            self.assertIn("error", reply)
        self.assertEqual((self.player.choice, self.audio_file.exists()), ("auto", False))

    def test_put_that_cannot_save_is_500(self):
        self.player.fail = OSError("disk full")
        self.assertEqual(self.call("PUT", "/api/audio", {"device": "none"})[0], 500)

    def test_without_the_token_it_is_401(self):
        self.assertEqual(self.call("GET", "/api/audio", token=None)[0], 401)
        self.assertEqual(self.call("PUT", "/api/audio", {"device": "none"}, token="wrong")[0], 401)
        self.assertEqual(self.player.choice, "auto")

    def test_enumeration_failure_is_reported_not_raised(self):
        with mock.patch.object(server, "list_devices", lambda: ([], "no ALSA playback devices")):
            body = self.call("GET", "/api/audio")[1]
        self.assertEqual((body["devices"], body["enumeration_error"]), ([], "no ALSA playback devices"))

    def test_state_carries_the_audio_block(self):
        self.player.status = lambda: {"source": {"kind": "off"}, "audio": {"selected": "none"}}
        self.assertEqual(self.call("GET", "/api/state")[1]["audio"], {"selected": "none"})


if __name__ == "__main__":
    unittest.main()
