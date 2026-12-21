import logging
import threading

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from pipelines import AUDIO_SINK, VIDEO_SINK  # noqa: E402

# An interaudiosink going to NULL silences every other interaudiosink on the channel until it
# restarts (measured on GStreamer 1.24), so the old pipeline's sinks must reach NULL before the next
# source starts. A helper thread does that first, then sets the whole pipeline to NULL (a hung
# stream blocks only that thread), and the engine worker waits this long for the sinks.
RELEASE_WAIT_SECONDS = 1.0
# Past this many teardowns still pending, the next one runs on the caller, blocking it.
MAX_PENDING = 3
SLOW_RELEASE_NOTE = "source: the previous source is slow to release its sinks, so the new one's audio may be silenced"


class PadGate:
    """The branches a source pipeline has linked, and whether it may still gain one.

    Closing waits for a pad-added callback already inside, so once it returns no branch can appear
    that the sink lookup missed: uridecodebin may still expose pads on a source detached early.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.linked = set()
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True


class Teardown:
    def __init__(self):
        self.slots = threading.BoundedSemaphore(MAX_PENDING)

    def detach(self, pipe, gate=None):
        """Returns False when the sinks were still not released after RELEASE_WAIT_SECONDS."""
        if pipe is None:
            return True
        # Messages from a pipeline on its way out must not reach the engine or its log.
        pipe.get_bus().set_sync_handler(None, None)
        released = threading.Event()
        if not self.slots.acquire(blocking=False):
            logging.warning("%d source teardowns are still pending; tearing this one down in place", MAX_PENDING)
            self._close(pipe, gate, released)
            return True
        threading.Thread(target=self._background, args=(pipe, gate, released), daemon=True).start()
        if released.wait(RELEASE_WAIT_SECONDS):
            return True
        logging.warning("a replaced source pipeline is slow to release its sinks")
        return False

    def _background(self, pipe, gate, released):
        try:
            self._close(pipe, gate, released)
        finally:
            released.set()
            self.slots.release()

    @staticmethod
    def _close(pipe, gate, released):
        try:
            if gate is not None:
                gate.close()
            for name in (VIDEO_SINK, AUDIO_SINK):
                sink = pipe.get_by_name(name)
                if sink is None:
                    continue
                # A pipeline still in an async state change would set a sink put to NULL back to PLAYING;
                # unparented, it stays where it is put. A branch dropped on a streaming thread has no parent.
                parent = sink.get_parent()
                if parent is not None:
                    parent.remove(sink)
                sink.set_state(Gst.State.NULL)
        finally:
            released.set()
            pipe.set_state(Gst.State.NULL)
