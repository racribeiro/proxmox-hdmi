from collections import namedtuple

# What the bus handler queues for a BUFFERING message: the element that posted it and its percent.
Buffer = namedtuple("Buffer", "element percent")

# A source paused for buffering that is still below 100% after this long has stopped delivering;
# a slow link refills in well under it, and the picture has been black the whole time. It is the
# backstop for an http connection that stays up but starves: a silent one hits souphttpsrc's own
# 15 s timeout first, which reconnects with a Range request or fails into the error retry.
STALL_SECONDS = 30


class Buffering:
    """Which elements of one source pipeline are still filling, as the GStreamer buffering protocol asks.

    YouTube's two tracks buffer separately, so each posting element has its own level.
    """

    def __init__(self):
        self.levels = {}
        self.paused = False
        self.live = False

    def report(self, element, percent):
        """Returns "pause" when the pipeline should pause, "resume" when it may play again, else None."""
        self.levels[element] = percent
        if self.live:
            return None
        filled = all(level >= 100 for level in self.levels.values())
        if self.paused == filled:
            self.paused = not filled
            return "resume" if filled else "pause"
        return None
