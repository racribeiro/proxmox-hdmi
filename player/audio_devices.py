import os
import re
import subprocess

AUTO = "auto"
NONE = "none"
# The device string reaches alsasink, and ALSA PCM names such as file:'/x' would write files
# as root, so only plain hw: and plughw: names pass.
# The bare card id form (hw:HDMI,3) is what earlier versions of this player documented.
DEVICE_RE = re.compile(r"(plug)?hw:(CARD=)?[A-Za-z0-9_]{1,32},(DEV=)?[0-9]{1,2}")
MAX_DEVICE = 64
TIMEOUT_SECONDS = 2
NO_DEVICES = "no ALSA playback devices: is /dev/snd passed into the container?"

APLAY_RE = re.compile(r"^card (\d+): (\S+) \[(.*?)\], device (\d+): (.*?) \[(.*?)\]\s*$")
HDMI_RE = re.compile(r"\b(HDMI|DP|DisplayPort)\b", re.I)
JACK_RE = re.compile(r"name='[^']*,pcm=(\d+)\s+Jack'")


def clean_device(value):
    if not isinstance(value, str):
        raise ValueError("device must be a string")
    if len(value) > MAX_DEVICE or not (value in (AUTO, NONE) or DEVICE_RE.fullmatch(value)):
        raise ValueError("device must be auto, none or an ALSA hw: name such as hw:CARD=PCH,DEV=3")
    return value


def parse_aplay(text):
    devices = []
    for line in text.splitlines():
        m = APLAY_RE.match(line)
        if not m:
            continue
        card, card_id, card_name, device, name, detail = m.groups()
        hdmi = bool(HDMI_RE.search(name))
        # The bracket is the PCM's own name, which on HDMI is the attached monitor's model.
        if detail != name:
            name = f"{name} ({detail})"
        dev_id = f"hw:CARD={card_id},DEV={device}"
        if not DEVICE_RE.fullmatch(dev_id):
            dev_id = f"hw:{card},{device}"
        devices.append({
            "id": dev_id,
            "card": int(card),
            "card_id": card_id,
            "card_name": card_name,
            "device": int(device),
            "name": name,
            "hdmi": hdmi,
            "connected": None,
        })
    return devices


# amixer prints a name line, then a type line, then ": values=on" for each control.
def parse_jacks(text):
    jacks = {}
    pcm = None
    for line in text.splitlines():
        m = JACK_RE.search(line)
        if m:
            pcm = int(m.group(1))
        elif pcm is not None and line.strip().startswith(": values="):
            jacks[pcm] = line.split("=", 1)[1].strip() == "on"
            pcm = None
    return jacks


def _run(run, cmd):
    return run(cmd, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, env={**os.environ, "LC_ALL": "C"})


def list_devices(run=subprocess.run):
    """Returns (devices, error): every playback PCM, HDMI/DP flagged and, where the driver has
    jack controls, whether a display is connected. `error` explains an empty list."""
    try:
        devices = parse_aplay(_run(run, ["aplay", "-l"]).stdout)
    except FileNotFoundError:
        return [], "aplay is not installed"
    except subprocess.TimeoutExpired:
        return [], "aplay timed out"
    if not devices:
        return [], NO_DEVICES
    for card in sorted({d["card"] for d in devices}):
        try:
            jacks = parse_jacks(_run(run, ["amixer", "-c", str(card), "contents"]).stdout)
        except (OSError, subprocess.TimeoutExpired):
            continue
        for d in devices:
            if d["card"] == card and d["hdmi"]:
                d["connected"] = jacks.get(d["device"])
    return devices, None


def pick_hdmi(devices):
    ranked = sorted(devices, key=lambda d: (not d["hdmi"], d["connected"] is not True, d["card"], d["device"]))
    return ranked[0]["id"] if ranked and ranked[0]["hdmi"] else None


def resolve(choice, devices):
    if choice == NONE:
        return None
    if choice == AUTO:
        return pick_hdmi(devices)
    return choice
