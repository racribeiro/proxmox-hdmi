import json
import logging
import os
import secrets
import threading

MAX_PRESETS = 100
MAX_NAME = 60
PRESET_KINDS = ("stream", "youtube")


def clean_name(value):
    if not isinstance(value, str):
        raise ValueError("name must be a string")
    name = value.strip()
    if not 1 <= len(name) <= MAX_NAME or not name.isprintable():
        raise ValueError(f"name must be 1 to {MAX_NAME} printable characters")
    return name


# URIs may carry credentials, so the file is private to the player's user.
def write_private_json(path, data):
    tmp = path.with_name(path.name + ".part")
    try:
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            out = os.fdopen(fd, "w")
        except BaseException:
            os.close(fd)
            raise
        with out:
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class StreamStore:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()

    # A file that does not parse is moved aside instead of read as empty, which the next write would wipe.
    def _load(self):
        try:
            items = json.loads(self.path.read_text())
            if not isinstance(items, list):
                raise ValueError("not a list")
        except FileNotFoundError:
            return []
        except ValueError:
            bad = self.path.with_name(self.path.name + ".bad")
            os.replace(self.path, bad)
            logging.error("%s is not a list of saved streams; moved to %s", self.path, bad)
            return []
        # Presets saved before YouTube support have no kind and are streams.
        return [
            {**p, "kind": p.get("kind") if p.get("kind") in PRESET_KINDS else "stream", "loop": p.get("loop") is True}
            for p in items
            if isinstance(p, dict) and all(isinstance(p.get(k), str) for k in ("id", "name", "uri"))
        ]

    def _save(self, items):
        write_private_json(self.path, items)

    @staticmethod
    def _check_unique(items, name, own_id=None):
        if any(p["name"].casefold() == name.casefold() and p["id"] != own_id for p in items):
            raise ValueError("a saved stream with that name already exists")

    def list(self):
        with self._lock:
            return self._load()

    def create(self, name, kind, uri, loop):
        with self._lock:
            items = self._load()
            if len(items) >= MAX_PRESETS:
                raise ValueError(f"at most {MAX_PRESETS} saved streams")
            self._check_unique(items, name)
            ids = {p["id"] for p in items}
            preset_id = secrets.token_hex(4)
            while preset_id in ids:
                preset_id = secrets.token_hex(4)
            preset = {"id": preset_id, "name": name, "kind": kind, "uri": uri, "loop": loop}
            self._save(items + [preset])
            return preset

    def update(self, preset_id, name, kind, uri, loop):
        with self._lock:
            items = self._load()
            preset = next((p for p in items if p["id"] == preset_id), None)
            if preset is None:
                raise KeyError(preset_id)
            self._check_unique(items, name, preset_id)
            preset.update(name=name, kind=kind, uri=uri, loop=loop)
            self._save(items)
            return preset

    def delete(self, preset_id):
        with self._lock:
            items = self._load()
            kept = [p for p in items if p["id"] != preset_id]
            if len(kept) == len(items):
                raise KeyError(preset_id)
            self._save(kept)
