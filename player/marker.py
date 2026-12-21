from pipelines import MARKER


class Marker:
    """Tracks whether the buffering marker is lit on the current display pipeline.

    A display pipeline is built with the marker hidden, so reset() goes with every new one.
    """

    def __init__(self):
        self.shown = False

    def reset(self):
        self.shown = False

    def sync(self, display, wanted):
        if display is None or wanted == self.shown:
            return
        display.get_by_name(MARKER).set_property("alpha", 1.0 if wanted else 0.0)
        self.shown = wanted
