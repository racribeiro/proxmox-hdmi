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
        self.state = "playing"
        self.fail = fail

    def set_audio(self, choice):
        if self.fail:
            raise self.fail
        self.choice = choice
        self.state = "off" if choice == "none" else "starting"
        server.save_audio(choice)

    def status(self):
        return {"audio": {"selected": self.choice, "active": "hw:CARD=PCH,DEV=3", "state": self.state, "error": None}}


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
            "default": "auto", "devices": [DEVICE], "enumeration_error": None,
        }))

    def test_put_applies_and_persists_the_choice(self):
        status, body = self.call("PUT", "/api/audio", {"device": "hw:CARD=PCH,DEV=3"})
        self.assertEqual((status, body["selected"]), (200, "hw:CARD=PCH,DEV=3"))
        self.assertEqual(server.load_audio(), "hw:CARD=PCH,DEV=3")
        self.assertEqual(self.audio_file.stat().st_mode & 0o777, 0o600)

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
