import hmac
import ipaddress
import json
import math
import os
import re
import socket
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from audio_devices import AUTO, clean_device, list_devices, resolve
from audio_volume import DEFAULT_VOLUME, clean_mute, clean_volume
from linger import linger_close
from pipelines import audio_output_description, display_description, source_description
from postproc import gpu_postproc
from streams import PRESET_KINDS, StreamStore, clean_name, write_private_json
from uploads import HEAD_BYTES, matches
from youtube import clean_page_url

TOKEN = os.environ["PLAYER_TOKEN"]
PORT = int(os.environ.get("PLAYER_PORT", "8092"))
DATA = Path(os.environ.get("PLAYER_DATA", "/data"))
PREVIEW = Path(os.environ.get("PLAYER_PREVIEW", "/run/preview"))

KMS_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
MODE_RE = re.compile(r"^(\d+)x(\d+)$")
HOST_DRM = Path("/host-drm")
SYSFS_DRM = Path("/sys/class/drm")


def env_positive_int(name, default):
    raw = os.environ.get(name) or default
    if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
        raise SystemExit(f"{name} must be a positive integer, got {raw!r}")
    return int(raw)


def env_bind_address():
    raw = os.environ.get("PLAYER_BIND") or "0.0.0.0"
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        raise SystemExit(f"PLAYER_BIND must be an IPv4 or IPv6 address, got {raw!r}") from None


# An address that parses but is not on the host fails only here; exiting with a line keeps it
# out of a traceback (and a restart loop's worth of them).
def listen(bind, port):
    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if bind.version == 6 else socket.AF_INET

    try:
        return Server((str(bind), port), Handler)
    except OSError as exc:
        raise SystemExit(f"cannot listen on {bind} port {port}: {exc.strerror}") from None


def read_connector_size(connector, name):
    try:
        if (connector / "status").read_text().strip() != "connected":
            return None
        lines = (connector / name).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    match = MODE_RE.fullmatch(lines[0].strip()) if lines else None
    return (int(match.group(1)), int(match.group(2))) if match else None


def display_size():
    # A host-written `mode` file wins; stock kernels only have `modes` (preferred mode first),
    # used when no `mode` file is found. Containers that hide sysfs detect nothing here.
    connectors = [HOST_DRM, *sorted(SYSFS_DRM.glob("card*-*"))]
    for name in ("mode", "modes"):
        for connector in connectors:
            size = read_connector_size(connector, name)
            if size:
                return size
    return None


def display_dimensions():
    if os.environ.get("PLAYER_WIDTH") or os.environ.get("PLAYER_HEIGHT"):
        return env_positive_int("PLAYER_WIDTH", "1920"), env_positive_int("PLAYER_HEIGHT", "1080")
    return display_size() or (1920, 1080)


# These values are pasted into the kmssink description that Gst.parse_launch reads.
def env_kms_name(name):
    raw = os.environ.get(name) or None
    if raw is not None and not KMS_NAME_RE.match(raw):
        raise SystemExit(f"{name} may only contain letters, digits and _.:-, got {raw!r}")
    return raw


# Validated at startup because the device ends up on alsasink; a bad value is a config error.
def env_audio_device(name):
    try:
        return clean_device(os.environ.get(name) or AUTO)
    except ValueError as exc:
        raise SystemExit(f"{name}: {exc}") from None


def env_int(name, default):
    raw = os.environ.get(name) or str(default)
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from None

KMS_DRIVER = env_kms_name("PLAYER_KMS_DRIVER")
KMS_BUS_ID = env_kms_name("PLAYER_KMS_BUS_ID")
KMS_SKIP_VSYNC = os.environ.get("PLAYER_KMS_SKIP_VSYNC") == "1"
WIDTH, HEIGHT = display_dimensions()
AUDIO_DEFAULT = env_audio_device("PLAYER_AUDIO_DEVICE")
MAX_AV_OFFSET_MS = 10000


def env_av_offset(name):
    value = env_int(name, 0)
    if abs(value) > MAX_AV_OFFSET_MS:
        raise SystemExit(f"{name} must be between -{MAX_AV_OFFSET_MS} and {MAX_AV_OFFSET_MS}, got {value}")
    return value


AV_OFFSET_MS = env_av_offset("PLAYER_AV_OFFSET_MS")
MAX_UPLOAD = 100 * 1024 * 1024
UPLOAD_CHUNK = 1024 * 1024
RETRY_SECONDS = 5

IMAGES = DATA / "images"
STATE_FILE = DATA / "state.json"
AUDIO_FILE = DATA / "audio.json"
streams = StreamStore(DATA / "streams.json")
STATIC = Path(__file__).with_name("static")

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
PRESET_ID_RE = re.compile(r"[0-9a-f]{8}")
IMAGE_EXT = {".jpg", ".jpeg", ".png"}
VIDEO_EXT = {".mp4"}
STREAM_SCHEMES = {"rtsp", "rtspt", "rtsps", "http", "https", "udp", "srt", "rtmp"}
# Gst.parse_launch reads the same syntax as gst-launch, so a URI carrying whitespace,
# quotes or "!" could add elements; only plain URI characters pass.
URI_RE = re.compile(r"^[A-Za-z0-9._~:/?#\[\]@$&()*+,;=%-]+$")


class BodyTooLarge(ValueError):
    pass


def validate(source):
    if not isinstance(source, dict):
        raise ValueError("body must be a JSON object")
    kind = source.get("kind")
    if kind == "off":
        return {"kind": "off"}
    if kind == "stream":
        uri = str(source.get("uri", "")).strip()
        if not URI_RE.match(uri) or urlparse(uri).scheme not in STREAM_SCHEMES:
            raise ValueError("unsupported stream URI")
        return {"kind": "stream", "uri": uri, "loop": clean_loop(source)}
    if kind == "youtube":
        options = segment_options(source)
        if options.get("duration_seconds", 0) > 300:
            raise ValueError("highlight duration must not exceed 300 seconds")
        if options.get("start_seconds", 0) and "duration_seconds" not in options:
            raise ValueError("a nonzero highlight start needs duration_seconds")
        return {"kind": "youtube", "url": clean_page_url(source.get("url")), "loop": clean_loop(source), **options}
    if kind == "image":
        name = str(source.get("name", ""))
        if not NAME_RE.match(name) or not (IMAGES / name).is_file():
            raise ValueError("unknown image")
        return {"kind": "image", "name": name}
    if kind == "video":
        name = str(source.get("name", ""))
        if Path(name).suffix.lower() not in VIDEO_EXT or not NAME_RE.match(name) or not (IMAGES / name).is_file():
            raise ValueError("unknown MP4 video")
        options = segment_options(source)
        if options.get("start_seconds", 0) and "duration_seconds" not in options:
            raise ValueError("a nonzero highlight start needs duration_seconds")
        if options.get("duration_seconds", 0) > 300:
            raise ValueError("highlight duration must not exceed 300 seconds")
        return {"kind": "video", "name": name, "loop": clean_loop(source), **options}
    raise ValueError("kind must be stream, youtube, image, video or off")


def segment_options(source):
    options = {}
    for key in ("start_seconds", "duration_seconds"):
        if key not in source:
            continue
        raw = source[key]
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be a finite number of seconds")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a finite number of seconds") from None
        if not math.isfinite(value) or value < 0 or value > 86400:
            raise ValueError(f"{key} must be between 0 and 86400 seconds")
        if key == "duration_seconds" and value == 0:
            raise ValueError("duration_seconds must be greater than zero")
        options[key] = value
    if options.get("start_seconds", 0) + options.get("duration_seconds", 0) > 86400:
        raise ValueError("the selected segment must end within 86400 seconds")
    return options


def clean_loop(source):
    loop = source.get("loop", False)
    if not isinstance(loop, bool):
        raise ValueError("loop must be true or false")
    return loop


# A preset keeps its address in "uri" whatever its kind; a YouTube source calls it "url".
def clean_preset(body):
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    uri = body.get("uri")
    if not isinstance(uri, str):
        raise ValueError("uri must be a string")
    kind = body.get("kind", "stream")
    if kind not in PRESET_KINDS:
        raise ValueError("kind must be stream or youtube")
    source = validate({"kind": kind, "uri": uri, "url": uri, "loop": body.get("loop", False)})
    return clean_name(body.get("name")), kind, source.get("uri") or source["url"], source["loop"]


def save_source(source):
    write_private_json(STATE_FILE, source)


def load_source():
    try:
        return validate(json.loads(STATE_FILE.read_text()))
    except (OSError, ValueError):
        return {"kind": "off"}


def save_audio(choice, volume, mute):
    write_private_json(AUDIO_FILE, {"device": choice, "volume": volume, "mute": mute})


# A saved choice overrides PLAYER_AUDIO_DEVICE; a file that is missing or unusable falls back to it.
def load_audio():
    try:
        return clean_device(json.loads(AUDIO_FILE.read_text())["device"])
    except (OSError, ValueError, KeyError, TypeError):
        return AUDIO_DEFAULT


def load_volume():
    try:
        return clean_volume(json.loads(AUDIO_FILE.read_text())["volume"])
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT_VOLUME


def load_mute():
    try:
        return clean_mute(json.loads(AUDIO_FILE.read_text())["mute"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def resolve_audio(choice):
    return resolve(choice, list_devices()[0] if choice == AUTO else [])


# A rebuilt display pipeline numbers its frames from 0 again, so leftovers would outrank them.
def clear_preview():
    for old in PREVIEW.glob("*.jpg"):
        old.unlink(missing_ok=True)


def latest_preview():
    frames = sorted(PREVIEW.glob("*.jpg"), key=lambda p: int(p.stem))
    # multifilesink may still be writing the newest frame; a complete JPEG ends with EOI.
    for frame in reversed(frames[-2:]):
        try:
            data = frame.read_bytes()
        except FileNotFoundError:
            continue
        if data.endswith(b"\xff\xd9"):
            return data
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "proxmox-hdmi-player"
    # Per socket read, so a slow client is cut off but an upload that keeps sending is not.
    timeout = 10
    unread_body = False

    def log_message(self, fmt, *args):
        pass

    def _authorized(self):
        header = self.headers.get("Authorization", "")
        given = header.removeprefix("Bearer ").encode()
        return header.startswith("Bearer ") and hmac.compare_digest(given, TOKEN.encode())

    def _send(self, status, body=b"", ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=HTTPStatus.OK):
        self._send(status, json.dumps(obj).encode())

    def _error(self, status, message):
        self.unread_body = self.headers.get("Content-Length", "0").strip() not in ("", "0")
        self._json({"error": message}, status)

    def finish(self):
        super().finish()
        if self.unread_body:
            linger_close(self.connection)

    def _json_body(self, limit):
        try:
            return json.loads(self._body(limit))
        except RecursionError:
            raise ValueError("JSON nested too deeply") from None

    def _route(self, method):
        path = urlparse(self.path).path
        if method == "GET" and path == "/":
            return self._send(HTTPStatus.OK, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if not path.startswith("/api/"):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        if not self._authorized():
            return self._error(HTTPStatus.UNAUTHORIZED, "bad token")
        if method == "GET" and path == "/api/auth":
            return self._send(HTTPStatus.NO_CONTENT)
        if method == "GET" and path == "/api/state":
            return self._json(player.status())
        if method == "GET" and path == "/api/preview.jpg":
            frame = latest_preview()
            if frame is None:
                return self._send(HTTPStatus.NO_CONTENT)
            return self._send(HTTPStatus.OK, frame, "image/jpeg")
        if path == "/api/audio" and method in ("GET", "PUT"):
            return self._audio(method)
        if method == "POST" and path == "/api/source":
            try:
                source = validate(self._json_body(64 * 1024))
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, str(exc))
            try:
                player.set(source)
            except OSError:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "source could not be saved")
            return self._json(player.status())
        if path == "/api/streams" or path.startswith("/api/streams/"):
            try:
                return self._streams(method, path)
            except OSError:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "saved streams could not be read or written")
        if method == "GET" and path == "/api/images":
            names = sorted(p.name for p in IMAGES.iterdir() if NAME_RE.match(p.name) and p.is_file())
            return self._json({"images": names})
        if path.startswith("/api/images/"):
            name = unquote(path.removeprefix("/api/images/"))
            suffix = Path(name).suffix.lower()
            if not NAME_RE.match(name) or suffix not in IMAGE_EXT | VIDEO_EXT:
                return self._error(HTTPStatus.BAD_REQUEST, "name must end in .jpg, .jpeg, .png or .mp4")
            if method == "PUT":
                try:
                    length = self._content_length(MAX_UPLOAD)
                    head = self.rfile.read(min(HEAD_BYTES, length))
                    if len(head) < min(HEAD_BYTES, length):
                        raise ValueError("body shorter than Content-Length")
                    if not matches(suffix, head):
                        raise ValueError(f"file content is not a valid {suffix.lstrip('.').upper()}")
                    fd, tmp = tempfile.mkstemp(dir=IMAGES, prefix=".", suffix=".part")
                    try:
                        with os.fdopen(fd, "wb") as out:
                            out.write(head)
                            self._copy_body(out, length - len(head))
                        os.chmod(tmp, 0o644)
                        os.replace(tmp, IMAGES / name)
                    except BaseException:
                        Path(tmp).unlink(missing_ok=True)
                        raise
                except BodyTooLarge as exc:
                    return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
                except ValueError as exc:
                    return self._error(HTTPStatus.BAD_REQUEST, str(exc))
                except TimeoutError:
                    raise
                except OSError:
                    return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "upload could not be saved")
                return self._json({"name": name}, HTTPStatus.CREATED)
            if method == "DELETE":
                shown = player.status()["source"]
                if shown["kind"] in ("image", "video") and shown["name"] == name:
                    return self._error(HTTPStatus.CONFLICT, "media is on screen")
                (IMAGES / name).unlink(missing_ok=True)
                return self._send(HTTPStatus.NO_CONTENT)
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def _audio(self, method):
        if method == "PUT":
            try:
                body = self._json_body(4 * 1024)
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
                if not {"device", "volume", "mute"} & body.keys():
                    raise ValueError("body needs a device, a volume or a mute")
                choice = clean_device(body["device"]) if "device" in body else None
                volume = clean_volume(body["volume"]) if "volume" in body else None
                mute = clean_mute(body["mute"]) if "mute" in body else None
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, str(exc))
            try:
                player.set_audio(choice, volume, mute)
            except OSError:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "audio choice could not be saved")
        devices, error = list_devices()
        return self._json({
            **player.status()["audio"],
            "default": AUDIO_DEFAULT,
            "devices": devices,
            "enumeration_error": error,
        })

    def _streams(self, method, path):
        if path == "/api/streams" and method == "GET":
            return self._json({"streams": streams.list()})
        if path == "/api/streams" and method == "POST":
            try:
                preset = streams.create(*clean_preset(self._json_body(64 * 1024)))
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return self._json(preset, HTTPStatus.CREATED)
        preset_id = path.removeprefix("/api/streams/")
        if method in ("PUT", "DELETE") and PRESET_ID_RE.fullmatch(preset_id):
            try:
                if method == "DELETE":
                    streams.delete(preset_id)
                    return self._send(HTTPStatus.NO_CONTENT)
                return self._json(streams.update(preset_id, *clean_preset(self._json_body(64 * 1024))))
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, str(exc))
            except KeyError:
                return self._error(HTTPStatus.NOT_FOUND, "unknown stream")
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def _content_length(self, limit):
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ValueError("Content-Length must be a number") from None
        if length < 0:
            raise ValueError("Content-Length must not be negative")
        if length > limit:
            raise BodyTooLarge(f"body over {limit} bytes")
        return length

    def _body(self, limit):
        length = self._content_length(limit)
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("body shorter than Content-Length")
        return data

    def _copy_body(self, out, length):
        remaining = length
        while remaining:
            chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
            if not chunk:
                raise ValueError("body shorter than Content-Length")
            out.write(chunk)
            remaining -= len(chunk)

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")


if __name__ == "__main__":
    if len(TOKEN) < 16:
        raise SystemExit("PLAYER_TOKEN must be at least 16 characters")
    # Before Player: a bad address must not leave the display grabbed on the way out.
    httpd = listen(env_bind_address(), PORT)
    IMAGES.mkdir(parents=True, exist_ok=True)
    PREVIEW.mkdir(parents=True, exist_ok=True)
    from engine import Gst, Player

    print(f"output size: {WIDTH}x{HEIGHT}", flush=True)
    gpu_scale = gpu_postproc(Gst, WIDTH, HEIGHT)
    print("video convert and scale:", "vapostproc" if gpu_scale else "software", flush=True)
    player = Player(
        load_source(),
        save_source,
        display_description(PREVIEW, WIDTH, HEIGHT, KMS_DRIVER, KMS_BUS_ID, KMS_SKIP_VSYNC),
        clear_preview,
        lambda source: source_description(source, IMAGES, WIDTH, HEIGHT, AV_OFFSET_MS, gpu_scale=gpu_scale),
        RETRY_SECONDS,
        load_audio(),
        save_audio,
        audio_output_description(),
        resolve_audio,
        lambda source: source["kind"] == "youtube" or source.get("duration_seconds") is not None,
        load_volume(),
        load_mute(),
    )
    httpd.serve_forever()
