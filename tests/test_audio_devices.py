import subprocess
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "player"))

import audio_devices as ad  # noqa: E402

APLAY_X86 = """**** List of PLAYBACK Hardware Devices ****
card 0: PCH [HDA Intel PCH], device 0: ALC892 Analog [ALC892 Analog]
  Subdevices: 1/1
  Subdevice #0: subdevice #0
card 0: PCH [HDA Intel PCH], device 3: HDMI 0 [HDMI 0]
  Subdevices: 1/1
card 1: NVidia [HDA NVidia], device 3: HDMI 0 [HDMI 0]
  Subdevices: 1/1
card 1: NVidia [HDA NVidia], device 7: HDMI 1 [HDMI 1]
  Subdevices: 1/1
"""

APLAY_THOR = """**** List of PLAYBACK Hardware Devices ****
card 0: HDA [NVIDIA Jetson Thor AGX HDA], device 3: HDMI 0 [24P2W1G5]
  Subdevices: 1/1
card 0: HDA [NVIDIA Jetson Thor AGX HDA], device 7: HDMI 1 [HDMI 1]
card 0: HDA [NVIDIA Jetson Thor AGX HDA], device 8: HDMI 2 [HDMI 2]
card 0: HDA [NVIDIA Jetson Thor AGX HDA], device 9: HDMI 3 [HDMI 3]
"""

AMIXER_THOR = """numid=4,iface=CARD,name='HDMI/DP,pcm=3 Jack'
  ; type=BOOLEAN,access=r-------,values=1
  : values=on
numid=5,iface=CARD,name='HDMI/DP,pcm=7 Jack'
  ; type=BOOLEAN,access=r-------,values=1
  : values=off
numid=6,iface=CARD,name='HDMI/DP,pcm=8 Jack'
  ; type=BOOLEAN,access=r-------,values=1
  : values=off
numid=1,iface=MIXER,name='IEC958 Playback Switch'
  ; type=BOOLEAN,access=rw------,values=1
  : values=on
"""


def runner(outputs, raises=None):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if raises:
            raise raises
        return types.SimpleNamespace(stdout=outputs.get(" ".join(cmd), ""), returncode=0)

    run.calls = calls
    return run


class ParseAplayTest(unittest.TestCase):
    def test_x86_card_and_hdmi_ports_are_listed_with_alsa_ids(self):
        devices = ad.parse_aplay(APLAY_X86)
        self.assertEqual(
            [(d["id"], d["hdmi"]) for d in devices],
            [("hw:CARD=PCH,DEV=0", False), ("hw:CARD=PCH,DEV=3", True),
             ("hw:CARD=NVidia,DEV=3", True), ("hw:CARD=NVidia,DEV=7", True)],
        )
        self.assertEqual(
            devices[1], {"id": "hw:CARD=PCH,DEV=3", "card": 0, "card_id": "PCH", "card_name": "HDA Intel PCH",
                         "device": 3, "name": "HDMI 0", "hdmi": True, "connected": None},
        )

    def test_hdmi_is_flagged_from_the_pcm_name_even_when_the_bracket_holds_a_monitor_model(self):
        devices = ad.parse_aplay(APLAY_THOR)
        self.assertEqual([(d["device"], d["hdmi"]) for d in devices], [(3, True), (7, True), (8, True), (9, True)])
        self.assertEqual((devices[0]["id"], devices[0]["name"]), ("hw:CARD=HDA,DEV=3", "HDMI 0 (24P2W1G5)"))

    def test_a_dp_in_the_bracketed_detail_of_a_non_hdmi_device_is_not_hdmi(self):
        text = "card 1: PCH [HDA Intel PCH], device 0: ALC897 Analog [DP27 Monitor]"
        devices = ad.parse_aplay(text)
        self.assertEqual((devices[0]["name"], devices[0]["hdmi"]), ("ALC897 Analog (DP27 Monitor)", False))

    def test_empty_no_soundcards_and_garbage_give_no_devices(self):
        for text in ["", "aplay: device_list:274: no soundcards found...", "card x: y\n\x00\xff garbage"]:
            self.assertEqual(ad.parse_aplay(text), [])

    def test_card_id_that_is_not_a_valid_alsa_name_falls_back_to_the_card_number(self):
        text = "card 2: odd-id [Odd], device 1: HDMI 0 [HDMI 0]"
        self.assertEqual(ad.parse_aplay(text)[0]["id"], "hw:2,1")


class ParseJacksTest(unittest.TestCase):
    def test_jack_controls_map_pcm_number_to_connected(self):
        self.assertEqual(ad.parse_jacks(AMIXER_THOR), {3: True, 7: False, 8: False})

    def test_no_jacks_gives_an_empty_map(self):
        self.assertEqual(ad.parse_jacks(""), {})


class ListDevicesTest(unittest.TestCase):
    def test_connected_comes_from_the_jack_of_the_same_card_and_pcm(self):
        run = runner({"aplay -l": APLAY_THOR, "amixer -c 0 contents": AMIXER_THOR})
        devices, error = ad.list_devices(run)
        self.assertIsNone(error)
        self.assertEqual([d["connected"] for d in devices], [True, False, False, None])
        self.assertEqual(ad.resolve("auto", devices), "hw:CARD=HDA,DEV=3")

    def test_non_hdmi_devices_stay_unknown(self):
        run = runner({"aplay -l": APLAY_X86})
        devices, _ = ad.list_devices(run)
        self.assertEqual([d["connected"] for d in devices], [None] * 4)

    def test_no_cards_explains_that_dev_snd_may_be_missing(self):
        devices, error = ad.list_devices(runner({"aplay -l": "aplay: device_list:274: no soundcards found..."}))
        self.assertEqual((devices, error), ([], ad.NO_DEVICES))
        self.assertIn("/dev/snd", error)

    def test_missing_aplay_and_timeout_are_errors_not_exceptions(self):
        self.assertEqual(ad.list_devices(runner({}, FileNotFoundError()))[1], "aplay is not installed")
        self.assertEqual(ad.list_devices(runner({}, subprocess.TimeoutExpired("aplay", 2)))[1], "aplay timed out")


class PickHdmiTest(unittest.TestCase):
    def dev(self, card, device, hdmi=True, connected=None):
        return {"id": f"hw:{card},{device}", "card": card, "device": device, "hdmi": hdmi, "connected": connected}

    def test_prefers_connected_then_lowest_card_and_device(self):
        devices = [self.dev(0, 0, hdmi=False), self.dev(1, 3), self.dev(0, 7), self.dev(1, 8, connected=True)]
        self.assertEqual(ad.pick_hdmi(devices), "hw:1,8")
        self.assertEqual(ad.pick_hdmi(devices[:3]), "hw:0,7")

    def test_no_hdmi_device_gives_none(self):
        self.assertIsNone(ad.pick_hdmi([self.dev(0, 0, hdmi=False)]))
        self.assertIsNone(ad.pick_hdmi([]))


class ResolveTest(unittest.TestCase):
    def test_none_is_muted_auto_picks_hdmi_and_a_device_is_kept(self):
        devices = ad.parse_aplay(APLAY_X86)
        self.assertIsNone(ad.resolve("none", devices))
        self.assertEqual(ad.resolve("auto", devices), "hw:CARD=PCH,DEV=3")
        self.assertEqual(ad.resolve("hw:CARD=Gone,DEV=3", devices), "hw:CARD=Gone,DEV=3")


class CleanDeviceTest(unittest.TestCase):
    def test_accepts_auto_none_and_plain_hw_names(self):
        for value in ["auto", "none", "hw:CARD=PCH,DEV=3", "hw:0,3", "plughw:CARD=NVidia,DEV=7", "hw:CARD=PCH,3", "hw:HDMI,3"]:
            self.assertEqual(ad.clean_device(value), value)

    def test_rejects_names_that_alsa_would_treat_as_a_plugin_or_a_pipeline(self):
        bad = ["", "default", "file:'/etc/x'", "hw:0,3 ! fakesink", "hw:CARD=a b,DEV=1", "hw:CARD=PCH,DEV=3\n",
               "pulse", "hw:CARD=PCH", "x" * 65, "hw:CARD=" + "a" * 33 + ",DEV=1", "AUTO", None, 5, ["auto"]]
        for value in bad:
            with self.assertRaises(ValueError, msg=repr(value)):
                ad.clean_device(value)


if __name__ == "__main__":
    unittest.main()
