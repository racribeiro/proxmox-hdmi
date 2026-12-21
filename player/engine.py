import logging
import os
import queue
import threading
import time
from collections import deque

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from audio_devices import AUTO, NONE  # noqa: E402
from audio_recheck import Recheck  # noqa: E402
from audio_volume import DEFAULT_VOLUME, apply_level  # noqa: E402
from backoff import STABLE_PLAY_SECONDS, retry_delay  # noqa: E402
from buffering import STALL_SECONDS, Buffer, Buffering  # noqa: E402
from looping import eos_action, error_action  # noqa: E402
from marker import Marker  # noqa: E402
from pipelines import DECODERS, branch_for  # noqa: E402
from teardown import SLOW_RELEASE_NOTE, PadGate, Teardown  # noqa: E402

Gst.init(None)


class Player:
    """Keeps the display pipeline PLAYING and swaps one source pipeline feeding it.

    A third, persistent pipeline plays the sources' sound to an ALSA device. It is built and
    rebuilt apart from the other two, so an audio failure never stops or restarts the video.

    One worker thread owns every pipeline; set() only records the wanted source and wakes it,
    so a change that lands while a pipeline is being built is picked up on the next pass. A replaced
    source pipeline is torn down on a helper thread (see teardown.py), so one that hangs blocks nothing.
    describe(source) returns (description, branches); branches (or None) are linked by
    _on_pad_added as uridecodebin exposes its pads. When slow_describe(source) is true (a link
    yt-dlp must resolve), describe runs on a helper thread and its result comes back as an event,
    so the worker keeps serving the display, the audio and source changes meanwhile. The audio
    device is resolved the same way (resolve_audio may run aplay and amixer, which can hang).
    """

    def __init__(
        self, source, save, display_desc, before_display, describe, retry_seconds,
        audio_choice, save_audio, audio_desc, resolve_audio, slow_describe, audio_volume=DEFAULT_VOLUME, audio_mute=False,
    ):
        self.lock = threading.Lock()
        self.save_lock = threading.Lock()
        self.events = queue.Queue()
        self.source = source
        self.generation = 0
        self.save = save
        self.display_desc = display_desc
        self.before_display = before_display
        self.describe = describe
        self.slow_describe = slow_describe
        self.retry_seconds = retry_seconds
        self.log = deque(maxlen=15)
        self.started = None
        self.restarts = 0
        self.display_up = False
        self.source_up = False
        self.buffering = False
        self.audio_choice = audio_choice
        self.audio_generation = 0
        self.audio_level = (audio_volume, audio_mute)
        self.save_audio = save_audio
        self.audio_desc = audio_desc
        self.resolve_audio = resolve_audio
        self.audio_state = "off" if audio_choice == NONE else "starting"
        self.audio_active = None
        self.audio_error = None
        self.closed = False
        self.teardown = Teardown()
        self.gates = {}
        self.worker = threading.Thread(target=self._supervise, daemon=True)
        self.worker.start()

    def close(self, timeout=None):
        with self.lock:
            self.closed = True
        self.events.put(None)
        self.worker.join(timeout)

    def set(self, source):
        with self.save_lock:
            self.save(source)
            with self.lock:
                self.source = source
                self.generation += 1
                self.restarts = 0
        self.events.put(None)

    def set_audio(self, choice=None, volume=None, mute=None):
        with self.save_lock:
            level = (
                self.audio_level[0] if volume is None else volume,
                self.audio_level[1] if mute is None else mute,
            )
            self.save_audio(self.audio_choice if choice is None else choice, *level)
            with self.lock:
                if choice is not None:
                    self.audio_choice = choice
                    self.audio_generation += 1
                    self.audio_state = "off" if choice == NONE else "starting"
                self.audio_level = level
        self.events.put(None)

    def status(self):
        with self.lock:
            return {
                "source": self.source,
                "running": self.display_up and self.source_up,
                "buffering": self.buffering,
                "since": self.started,
                "restarts": self.restarts,
                "log": list(self.log),
                "audio": {
                    "selected": self.audio_choice,
                    "active": self.audio_active,
                    "state": self.audio_state,
                    "error": self.audio_error,
                    "volume": self.audio_level[0],
                    "mute": self.audio_level[1],
                },
            }

    # The shared log is cleared on every source switch and a failing device repeats its error
    # on every retry, so audio errors are also kept apart and logged once.
    def _note(self, text, audio_error=False):
        text = text[:300]
        with self.lock:
            if audio_error:
                if text == self.audio_error:
                    return
                self.audio_error = text
            self.log.append(text)

    def _watch(self, role, pipe):
        def on_message(bus, msg, _data):
            if msg.type == Gst.MessageType.STATE_CHANGED:
                if role in ("source", "audio") and msg.src is pipe and msg.parse_state_changed()[1] == Gst.State.PLAYING:
                    self.events.put((role, pipe, "up"))
            elif msg.type == Gst.MessageType.ERROR:
                err, _ = msg.parse_error()
                self._note(f"{role} error: {msg.src.get_name()}: {err.message}", role == "audio")
                self.events.put((role, pipe, "error"))
            elif msg.type == Gst.MessageType.WARNING:
                warn, _ = msg.parse_warning()
                self._note(f"{role} warning: {msg.src.get_name()}: {warn.message}")
            elif msg.type == Gst.MessageType.EOS:
                self.events.put((role, pipe, "eos"))
            elif msg.type == Gst.MessageType.BUFFERING and role == "source":
                self.events.put((role, pipe, Buffer(msg.src, msg.parse_buffering())))
            return Gst.BusSyncReply.DROP

        return on_message

    def _start(self, role, desc, branches=None, device=None):
        audio = role == "audio"
        try:
            pipe = Gst.parse_launch(desc)
        except GLib.Error as exc:
            self._note(f"{role}: {exc.message}", audio)
            return None
        # parse_launch returns a lone element as it is, and a stream description is only uridecodebin.
        if not isinstance(pipe, Gst.Pipeline):
            lone, pipe = pipe, Gst.Pipeline.new(None)
            pipe.add(lone)
        if branches:
            # One set for every decoder: YouTube's separate video and audio tracks fill one branch each.
            gate = self.gates[pipe] = PadGate()
            for name in DECODERS:
                decoder = pipe.get_by_name(name)
                if decoder is not None:
                    decoder.connect("pad-added", self._on_pad_added, pipe, branches, gate)
        if device:
            pipe.get_by_name("out").set_property("device", device)
            with self.lock:
                level = self.audio_level
            apply_level(pipe, *level)
        pipe.get_bus().set_sync_handler(self._watch(role, pipe), None)
        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            # The bus handler has usually recorded why already.
            if not (audio and self.audio_error):
                self._note(f"{role}: could not start", audio)
            self._stop(pipe)
            return None
        return pipe

    # Runs on a streaming thread. Nothing may be raised here, and a branch that fails to link
    # is only logged: the rest of the media still plays.
    # rtspsrc can fire pad-added from several streaming threads, so choosing a branch and
    # recording it as linked happen under one lock, and a pipe being torn down links nothing more.
    def _on_pad_added(self, _element, pad, pipe, branches, gate):
        bin_ = None
        try:
            with gate.lock:
                if gate.closed:
                    return
                caps = pad.get_current_caps() or pad.query_caps(None)
                name = caps.get_structure(0).get_name()
                branch = branch_for(name, gate.linked)
                bin_ = Gst.parse_bin_from_description(branches[branch], True)
                pipe.add(bin_)
                bin_.sync_state_with_parent()
                result = pad.link(bin_.get_static_pad("sink"))
                if result != Gst.PadLinkReturn.OK:
                    self._note(f"source: could not link {branch} pad ({name}): {result}")
                    self._drop_bin(pipe, bin_)
                    return
                if branch != "discard":
                    gate.linked.add(branch)
        except Exception as exc:
            self._note(f"source: could not link a pad: {exc}")
            self._drop_bin(pipe, bin_)

    @staticmethod
    def _drop_bin(pipe, bin_):
        if bin_ is None:
            return
        try:
            bin_.set_state(Gst.State.NULL)
            pipe.remove(bin_)
        except Exception:
            pass

    def _start_audio(self, choice, device=None):
        if choice == NONE:
            state = "off"
        elif isinstance(device, Exception):
            self._note(f"audio: {device}", True)
            device = None
            state = "error"
        else:
            state = "no-device" if device is None else "starting"
        pipe = self._start("audio", self.audio_desc, device=device) if device else None
        if pipe is not None:
            print("audio output:", device, flush=True)
        with self.lock:
            self.audio_active = device
            self.audio_state = "error" if device and pipe is None else state
        return pipe

    def _stop(self, pipe):
        if pipe is not None:
            self.gates.pop(pipe, None)
            pipe.set_state(Gst.State.NULL)
            pipe.get_bus().set_sync_handler(None, None)

    def _detach(self, pipe):
        return self.teardown.detach(pipe, self.gates.pop(pipe, None))

    # The worker owns every pipeline, so if it dies playback is gone while status() still reads
    # running; exiting lets compose's restart policy bring the whole player back.
    def _supervise(self):
        try:
            self._run()
        except Exception:
            logging.exception("player worker crashed")
            os._exit(1)

    def _run(self):
        display = src = built = audio = audio_built = pending = audio_pending = applied_level = None
        display_retry = src_retry = src_started = audio_retry = 0.0
        src_up_at = paused_at = None
        src_seeked = None
        src_slow = False
        buffering = Buffering()
        marker = Marker()
        recheck = Recheck()
        failures = attempt = audio_attempt = 0
        while True:
            with self.lock:
                if self.closed:
                    break
            now = time.monotonic()
            if display is None and now >= display_retry:
                self.before_display()
                display = self._start("display", self.display_desc)
                marker.reset()
                if display is None:
                    display_retry = now + self.retry_seconds
                with self.lock:
                    self.display_up = display is not None
            with self.lock:
                want = (self.source, self.generation)
            if want != built or (src is None and pending is None and now >= src_retry):
                released = self._detach(src)
                src = pending = src_up_at = paused_at = None
                buffering = Buffering()
                if want != built:
                    failures = 0
                    with self.lock:
                        self.log.clear()
                if not released:
                    self._note(SLOW_RELEASE_NOTE)
                built = want
                with self.lock:
                    self.source_up = False
                    self.started = None
                # Every build describes afresh: resolved YouTube media URLs expire after some hours.
                src_slow = self.slow_describe(want[0])
                if src_slow:
                    attempt += 1
                    pending = attempt
                    self._note("source: looking up the media address")
                    threading.Thread(target=self._describe_later, args=(want[0], attempt), daemon=True).start()
                else:
                    src = self._start_source(want, self._describe(want[0]))
                    src_started, src_seeked = time.monotonic(), None
                    if src is None:
                        src_retry = now + self.retry_seconds

            # paused_at is set only for a source actually paused for buffering, and cleared on resume,
            # stall, failure and rebuild, so it alone says whether the marker belongs on screen.
            marker.sync(display, paused_at is not None)
            if (paused_at is not None) != self.buffering:
                with self.lock:
                    self.buffering = paused_at is not None

            with self.lock:
                want_audio = (self.audio_choice, self.audio_generation)
            if want_audio != audio_built or (audio is None and audio_retry and now >= audio_retry):
                self._stop(audio)
                audio = audio_pending = applied_level = None
                with self.lock:
                    self.audio_active = None
                    if want_audio != audio_built:
                        self.audio_error = None
                audio_built = want_audio
                audio_retry = 0.0
                if want_audio[0] == NONE:
                    self._start_audio(NONE)
                else:
                    audio_attempt += 1
                    audio_pending = audio_attempt
                    threading.Thread(target=self._resolve_later, args=(want_audio[0], audio_attempt), daemon=True).start()

            with self.lock:
                level = self.audio_level
            if audio is not None and level != applied_level:
                apply_level(audio, *level)
                applied_level = level

            if recheck.due(now, want_audio[0] == AUTO and audio_pending is None and not audio_retry):
                audio_attempt += 1
                recheck.pending = audio_attempt
                threading.Thread(target=self._resolve_later, args=(AUTO, audio_attempt, "recheck"), daemon=True).start()

            waits = [display_retry - now] if display is None else []
            if recheck.wait(now) is not None:
                waits.append(recheck.wait(now))
            if src is None and pending is None:
                waits.append(src_retry - now)
            if audio is None and audio_retry:
                waits.append(audio_retry - now)
            if paused_at is not None:
                waits.append(paused_at + STALL_SECONDS - now)
            try:
                event = self.events.get(timeout=max(min(waits), 0) if waits else None)
            except queue.Empty:
                if paused_at is None or time.monotonic() < paused_at + STALL_SECONDS:
                    continue
                event = ("source", src, "stall")
            if event is None:
                continue
            role, pipe, kind = event
            now = time.monotonic()
            if role == "resolve":
                if pipe == audio_pending:
                    audio_pending = None
                    with self.lock:
                        current = (self.audio_choice, self.audio_generation)
                    if current != audio_built:
                        continue
                    audio = self._start_audio(audio_built[0], kind)
                    applied_level = None
                    with self.lock:
                        failed = self.audio_state == "error"
                    audio_retry = now + self.retry_seconds if failed else 0.0
                continue
            if role == "recheck":
                if pipe == recheck.pending:
                    recheck.settle(now)
                    with self.lock:
                        current = (self.audio_choice, self.audio_generation)
                        active = self.audio_active
                    # A failed listing returns None, which is never a real hotplug.
                    if current == audio_built and not isinstance(kind, Exception) and kind is not None and recheck.confirm(kind, active):
                        self._note(f"audio: auto now picks {kind}, rebuilding")
                        self._stop(audio)
                        audio = self._start_audio(audio_built[0], kind)
                        applied_level = None
                        with self.lock:
                            failed = self.audio_state == "error"
                        audio_retry = now + self.retry_seconds if failed else 0.0
                continue
            if role == "describe":
                if pipe == pending:
                    pending = None
                    with self.lock:
                        current = (self.source, self.generation)
                    if current != built:
                        continue
                    if not isinstance(kind, Exception):
                        self._note("source: media address found, starting")
                    src = self._start_source(built, kind)
                    src_started, src_seeked = now, None
                    if src is None:
                        failures += 1
                        src_retry = now + self._source_retry_delay(failures)
                continue
            if isinstance(kind, Buffer):
                if pipe is src:
                    action = self._buffer(src, buffering, kind)
                    if action == "pause":
                        paused_at = now
                    elif action == "resume":
                        # Time spent paused is not play: shift the start so the stable-play clock skips it.
                        if src_up_at is not None and paused_at is not None:
                            src_up_at += now - paused_at
                        paused_at = None
                continue
            looping = role == "source" and pipe is src and built[0].get("loop", False)
            if kind == "eos" and not looping:
                self._note(f"{role}: end of stream")
            elif kind == "stall":
                self._note(f"source: stalled while buffering for {STALL_SECONDS:g} s")
            if kind == "up":
                if pipe is src:
                    with self.lock:
                        first_up = not self.source_up
                        if first_up:
                            self.source_up = True
                            self.started = time.time()
                    if first_up:
                        src_up_at = now
                        self._note("source: playing")
                elif pipe is audio:
                    with self.lock:
                        self.audio_state = "playing"
                        self.audio_error = None
            elif role == "audio":
                if pipe is audio:
                    self._stop(audio)
                    audio = None
                    audio_retry = now + self.retry_seconds
                    with self.lock:
                        self.audio_state = "error"
                        if kind == "eos":
                            self.audio_error = "audio output pipeline ended"
            elif role == "display" and pipe is display:
                self._stop(display)
                display = None
                display_retry = now + self.retry_seconds
                with self.lock:
                    self.display_up = False
            elif role == "source" and pipe is src:
                loop = built[0].get("loop", False)
                if kind == "eos":
                    if built[0].get("duration_seconds") is not None:
                        action = "done"
                    else:
                        action = eos_action(loop, now - src_started, lambda: self._rewind(src))
                elif kind == "stall":
                    action = "retry"
                else:
                    action = error_action(loop, None if src_seeked is None else now - src_seeked)
                    if action == "rebuild":
                        self._note("source: error right after loop seek, rebuilding")
                if action == "seek":
                    src_started = src_seeked = now
                    continue
                if not self._detach(src):
                    self._note(SLOW_RELEASE_NOTE)
                src = None
                played_until = now if paused_at is None else paused_at
                played = src_up_at is not None and played_until - src_up_at >= STABLE_PLAY_SECONDS
                src_up_at = paused_at = None
                with self.lock:
                    self.source_up = False
                    self.started = None
                    if action == "retry" and built[1] == self.generation:
                        self.restarts += 1
                if action == "done":
                    src_retry = now + 86400
                elif action != "retry":
                    src_retry = now
                elif src_slow:
                    failures = 1 if played else failures + 1
                    src_retry = now + self._source_retry_delay(failures)
                else:
                    src_retry = now + self.retry_seconds
        self._detach(src)
        for pipe in (audio, display):
            self._stop(pipe)

    # A source that cannot be described (yt-dlp failed, or returned something unsafe) is retried
    # like one that cannot start.
    def _describe(self, source):
        try:
            return self.describe(source)
        except Exception as exc:
            return exc

    # A YouTube lookup runs yt-dlp and may be rate-limited, so its retries back off.
    def _source_retry_delay(self, failures):
        delay = retry_delay(self.retry_seconds, failures)
        self._note(f"source: retrying in {delay:g} s")
        return delay

    def _describe_later(self, source, attempt):
        self.events.put(("describe", attempt, self._describe(source)))

    # resolve_audio may run aplay and amixer, so a failure of it must come back like a failed start.
    def _resolve_later(self, choice, attempt, role="resolve"):
        try:
            device = self.resolve_audio(choice)
        except Exception as exc:
            device = exc
        self.events.put((role, attempt, device))

    def _start_source(self, want, described):
        if isinstance(described, Exception):
            self._note(f"source: {described}")
            pipe = None
        else:
            pipe = self._start("source", *described)
        if pipe is None:
            with self.lock:
                if want[1] == self.generation:
                    self.restarts += 1
        return pipe

    def _buffer(self, pipe, buffering, buffer):
        action = buffering.report(buffer.element, buffer.percent)
        if action == "pause":
            # Only a live pipeline answers NO_PREROLL, and it cannot be known before: the decoders
            # add their sources as they go, and the first set_state(PLAYING) answers ASYNC even for a
            # live source. A live pipeline must keep running through buffering, so the one pause it
            # gets here is undone at once; live sources rarely post buffering at all.
            if pipe.set_state(Gst.State.PAUSED) == Gst.StateChangeReturn.NO_PREROLL:
                buffering.live = True
                buffering.paused = False
                pipe.set_state(Gst.State.PLAYING)
                return None
            self._note("source: buffering")
        elif action == "resume":
            pipe.set_state(Gst.State.PLAYING)
            self._note("source: buffered, playing")
        return action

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
