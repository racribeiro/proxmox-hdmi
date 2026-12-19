import logging
import os
import queue
import threading
import time
from collections import deque

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from looping import eos_action, error_action  # noqa: E402

Gst.init(None)


class Player:
    """Keeps the display pipeline PLAYING and swaps one source pipeline feeding it.

    One worker thread owns every pipeline; set() only records the wanted source and wakes it,
    so a change that lands while a pipeline is being built is picked up on the next pass.
    """

    def __init__(self, source, save, display_desc, before_display, describe, retry_seconds):
        self.lock = threading.Lock()
        self.events = queue.Queue()
        self.source = source
        self.generation = 0
        self.save = save
        self.display_desc = display_desc
        self.before_display = before_display
        self.describe = describe
        self.retry_seconds = retry_seconds
        self.log = deque(maxlen=15)
        self.started = None
        self.restarts = 0
        self.display_up = False
        self.source_up = False
        threading.Thread(target=self._supervise, daemon=True).start()

    def set(self, source):
        with self.lock:
            self.save(source)
            self.source = source
            self.generation += 1
            self.restarts = 0
        self.events.put(None)

    def status(self):
        with self.lock:
            return {
                "source": self.source,
                "running": self.display_up and self.source_up,
                "since": self.started,
                "restarts": self.restarts,
                "log": list(self.log),
            }

    def _note(self, text):
        with self.lock:
            self.log.append(text[:300])

    def _watch(self, role, pipe):
        def on_message(bus, msg, _data):
            if msg.type == Gst.MessageType.STATE_CHANGED:
                if role == "source" and msg.src is pipe and msg.parse_state_changed()[1] == Gst.State.PLAYING:
                    self.events.put((role, pipe, "up"))
            elif msg.type == Gst.MessageType.ERROR:
                err, _ = msg.parse_error()
                self._note(f"{role} error: {msg.src.get_name()}: {err.message}")
                self.events.put((role, pipe, "error"))
            elif msg.type == Gst.MessageType.WARNING:
                warn, _ = msg.parse_warning()
                self._note(f"{role} warning: {msg.src.get_name()}: {warn.message}")
            elif msg.type == Gst.MessageType.EOS:
                self.events.put((role, pipe, "eos"))
            return Gst.BusSyncReply.DROP

        return on_message

    def _start(self, role, desc):
        try:
            pipe = Gst.parse_launch(desc)
        except GLib.Error as exc:
            self._note(f"{role}: {exc.message}")
            return None
        pipe.get_bus().set_sync_handler(self._watch(role, pipe), None)
        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self._note(f"{role}: could not start")
            self._stop(pipe)
            return None
        return pipe

    @staticmethod
    def _stop(pipe):
        if pipe is not None:
            pipe.set_state(Gst.State.NULL)
            pipe.get_bus().set_sync_handler(None, None)

    # The worker owns every pipeline, so if it dies playback is gone while status() still reads
    # running; exiting lets compose's restart policy bring the whole player back.
    def _supervise(self):
        try:
            self._run()
        except Exception:
            logging.exception("player worker crashed")
            os._exit(1)

    def _run(self):
        display = src = built = None
        display_retry = src_retry = src_started = 0.0
        src_seeked = None
        while True:
            now = time.monotonic()
            if display is None and now >= display_retry:
                self.before_display()
                display = self._start("display", self.display_desc)
                if display is None:
                    display_retry = now + self.retry_seconds
                with self.lock:
                    self.display_up = display is not None
            with self.lock:
                want = (self.source, self.generation)
            if want != built or (src is None and now >= src_retry):
                self._stop(src)
                if want != built:
                    with self.lock:
                        self.log.clear()
                built = want
                src = self._start("source", self.describe(want[0]))
                src_started = time.monotonic()
                src_seeked = None
                with self.lock:
                    self.source_up = False
                    if src is not None:
                        self.started = time.time()
                    elif want[1] == self.generation:
                        self.restarts += 1
                if src is None:
                    src_retry = now + self.retry_seconds

            waits = [t - now for t, pipe in ((display_retry, display), (src_retry, src)) if pipe is None]
            try:
                event = self.events.get(timeout=max(min(waits), 0) if waits else None)
            except queue.Empty:
                continue
            if event is None:
                continue
            role, pipe, kind = event
            now = time.monotonic()
            looping = role == "source" and pipe is src and built[0].get("loop", False)
            if kind == "eos" and not looping:
                self._note(f"{role}: end of stream")
            if kind == "up":
                if pipe is src:
                    with self.lock:
                        self.source_up = True
            elif role == "display" and pipe is display:
                self._stop(display)
                display = None
                display_retry = now + self.retry_seconds
                with self.lock:
                    self.display_up = False
            elif role == "source" and pipe is src:
                loop = built[0].get("loop", False)
                if kind == "eos":
                    action = eos_action(loop, now - src_started, lambda: self._rewind(src))
                else:
                    action = error_action(loop, None if src_seeked is None else now - src_seeked)
                    if action == "rebuild":
                        self._note("source: error right after loop seek, rebuilding")
                if action == "seek":
                    src_started = src_seeked = now
                    continue
                self._stop(src)
                src = None
                with self.lock:
                    self.source_up = False
                    if action == "retry" and built[1] == self.generation:
                        self.restarts += 1
                src_retry = now + (self.retry_seconds if action == "retry" else 0)

    def _rewind(self, pipe):
        self._note("source: end of stream, looping")
        # A seek on a live source (RTSP) is refused outright; ask first so that it logs as such.
        query = Gst.Query.new_seeking(Gst.Format.TIME)
        ok = pipe.query(query) and query.parse_seeking()[1] and pipe.seek(
            1.0, Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
            Gst.SeekType.SET, 0, Gst.SeekType.NONE, -1,
        )
        if not ok:
            self._note("source: seek to start failed, rebuilding")
        return ok
