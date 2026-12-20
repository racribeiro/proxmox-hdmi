import hmac
import json
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from pipelines import display_description, source_description
from streams import StreamStore, clean_name

TOKEN = os.environ["PLAYER_TOKEN"]
PORT = int(os.environ.get("PLAYER_PORT", "8092"))
DATA = Path(os.environ.get("PLAYER_DATA", "/data"))
PREVIEW = Path(os.environ.get("PLAYER_PREVIEW", "/run/preview"))

KMS_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
MODE_RE = re.compile(r"^(\d+)x(\d+)$")


def env_positive_int(name, default):
    raw = os.environ.get(name) or default
    if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
        raise SystemExit(f"{name} must be a positive integer, got {raw!r}")
    return int(raw)


def display_size():
    # DRM exposes the active mode on connected connectors. Some containers hide this
    # sysfs attribute; in that case explicit settings remain the fallback.
    mode_paths = [Path("/host-drm/mode"), *sorted(Path("/sys/class/drm").glob("card*-*/mode"))]
    for mode_path in mode_paths:
        connector = mode_path.parent
        try:
            if (connector / "status").read_text().strip() != "connected":
                continue
            match = MODE_RE.fullmatch(mode_path.read_text().strip())
            if match:
                return int(match.group(1)), int(match.group(2))
        except OSError:
            continue
    return None


def display_dimensions():
    detected = display_size()
    if detected:
        return detected
    return env_positive_int("PLAYER_WIDTH", "1920"), env_positive_int("PLAYER_HEIGHT", "1080")


# These values are pasted into the kmssink description that Gst.parse_launch reads.
def env_kms_name(name):
    raw = os.environ.get(name) or None
    if raw is not None and not KMS_NAME_RE.match(raw):
        raise SystemExit(f"{name} may only contain letters, digits and _.:-, got {raw!r}")
    return raw

KMS_DRIVER = env_kms_name("PLAYER_KMS_DRIVER")
KMS_BUS_ID = env_kms_name("PLAYER_KMS_BUS_ID")
KMS_SKIP_VSYNC = os.environ.get("PLAYER_KMS_SKIP_VSYNC") == "1"
PLAYER_AUDIO_DEVICE = os.environ.get("PLAYER_AUDIO_DEVICE", "hw:HDMI,3")
if not re.fullmatch(r"[A-Za-z0-9_,:.-]+", PLAYER_AUDIO_DEVICE):
    raise SystemExit("PLAYER_AUDIO_DEVICE contains unsupported characters")
WIDTH, HEIGHT = display_dimensions()
MAX_UPLOAD = 100 * 1024 * 1024
RETRY_SECONDS = 5

IMAGES = DATA / "images"
STATE_FILE = DATA / "state.json"
streams = StreamStore(DATA / "streams.json")
STATIC = Path(__file__).with_name("static")

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
PRESET_ID_RE = re.compile(r"[0-9a-f]{8}")
IMAGE_EXT = {".jpg", ".jpeg", ".png"}
VIDEO_EXT = {".mp4"}
STREAM_SCHEMES = {"rtsp", "rtspt", "rtsps", "http", "https", "udp", "srt", "rtmp"}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
# Gst.parse_launch reads the same syntax as gst-launch, so a URI carrying whitespace,
# quotes or "!" could add elements; only plain URI characters pass.
URI_RE = re.compile(r"^[A-Za-z0-9._~:/?#\[\]@$&()*+,;=%-]+$")


class BodyTooLarge(ValueError):
    pass


def validate(source):
    kind = source.get("kind")
    if kind == "off":
        return {"kind": "off"}
    if kind == "stream":
        uri = str(source.get("uri", "")).strip()
        if not URI_RE.match(uri) or urlparse(uri).scheme not in STREAM_SCHEMES:
            raise ValueError("unsupported stream URI")
        return {"kind": "stream", "uri": uri}
    if kind == "youtube":
        url = str(source.get("url", "")).strip()
        parsed = urlparse(url)
        if (len(url) > 2048 or parsed.scheme != "https" or parsed.hostname not in YOUTUBE_HOSTS
                or not parsed.path or any(ord(char) < 33 for char in url)):
            raise ValueError("enter an HTTPS YouTube video URL")
        return {"kind": "youtube", "url": url}
    if kind == "image":
        name = str(source.get("name", ""))
        if not NAME_RE.match(name) or not (IMAGES / name).is_file():
            raise ValueError("unknown image")
        return {"kind": "image", "name": name}
    if kind == "video":
        name = str(source.get("name", ""))
        if Path(name).suffix.lower() not in VIDEO_EXT or not NAME_RE.match(name) or not (IMAGES / name).is_file():
            raise ValueError("unknown MP4 video")
        return {"kind": "video", "name": name}
    raise ValueError("kind must be stream, image or off")


def clean_preset(body):
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    uri = body.get("uri")
    if not isinstance(uri, str):
        raise ValueError("uri must be a string")
    return clean_name(body.get("name")), validate({"kind": "stream", "uri": uri})["uri"]


def save_source(source):
    STATE_FILE.write_text(json.dumps(source))


def load_source():
    try:
        return validate(json.loads(STATE_FILE.read_text()))
    except (OSError, ValueError):
        return {"kind": "off"}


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
        self._json({"error": message}, status)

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
        if method == "POST" and path == "/api/source":
            try:
                source = validate(json.loads(self._body(64 * 1024)))
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, str(exc))
            player.set(source)
            return self._json(player.status())
        if path == "/api/streams" or path.startswith("/api/streams/"):
            try:
                return self._streams(method, path)
            except OSError:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "saved streams could not be read or written")
        if method == "GET" and path == "/api/images":
            names = sorted(p.name for p in IMAGES.iterdir() if p.is_file())
            return self._json({"images": names})
        if path.startswith("/api/images/"):
            name = unquote(path.removeprefix("/api/images/"))
            suffix = Path(name).suffix.lower()
            if not NAME_RE.match(name) or suffix not in IMAGE_EXT | VIDEO_EXT:
                return self._error(HTTPStatus.BAD_REQUEST, "name must end in .jpg, .jpeg, .png or .mp4")
            if method == "PUT":
                try:
                    data = self._body(MAX_UPLOAD)
                except BodyTooLarge as exc:
                    return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
                except ValueError as exc:
                    return self._error(HTTPStatus.BAD_REQUEST, str(exc))
                tmp = IMAGES / f".{name}.part"
                tmp.write_bytes(data)
                tmp.replace(IMAGES / name)
                return self._json({"name": name}, HTTPStatus.CREATED)
            if method == "DELETE":
                if player.status()["source"] in ({"kind": "image", "name": name}, {"kind": "video", "name": name}):
                    return self._error(HTTPStatus.CONFLICT, "media is on screen")
                (IMAGES / name).unlink(missing_ok=True)
                return self._send(HTTPStatus.NO_CONTENT)
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def _streams(self, method, path):
        if path == "/api/streams" and method == "GET":
            return self._json({"streams": streams.list()})
        if path == "/api/streams" and method == "POST":
            try:
                preset = streams.create(*clean_preset(json.loads(self._body(64 * 1024))))
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return self._json(preset, HTTPStatus.CREATED)
        preset_id = path.removeprefix("/api/streams/")
        if method in ("PUT", "DELETE") and PRESET_ID_RE.fullmatch(preset_id):
            try:
                if method == "DELETE":
                    streams.delete(preset_id)
                    return self._send(HTTPStatus.NO_CONTENT)
                return self._json(streams.update(preset_id, *clean_preset(json.loads(self._body(64 * 1024)))))
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, str(exc))
            except KeyError:
                return self._error(HTTPStatus.NOT_FOUND, "unknown stream")
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def _body(self, limit):
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ValueError("Content-Length must be a number") from None
        if length < 0:
            raise ValueError("Content-Length must not be negative")
        if length > limit:
            raise BodyTooLarge(f"body over {limit} bytes")
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("body shorter than Content-Length")
        return data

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
    IMAGES.mkdir(parents=True, exist_ok=True)
    PREVIEW.mkdir(parents=True, exist_ok=True)
    from engine import Player

    player = Player(
        load_source(),
        save_source,
        display_description(PREVIEW, WIDTH, HEIGHT, KMS_DRIVER, KMS_BUS_ID, KMS_SKIP_VSYNC),
        clear_preview,
        lambda source: source_description(source, IMAGES, WIDTH, HEIGHT, PLAYER_AUDIO_DEVICE),
        RETRY_SECONDS,
    )
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
