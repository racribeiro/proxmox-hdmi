# Each check is one resolve (aplay -l plus one amixer per sound card, a few milliseconds of CPU
# on a helper thread), so one every 10 s costs well under 1% of the container's single core,
# and a monitor plugged in is picked up within two checks.
RECHECK_SECONDS = 10


class Recheck:
    seconds = RECHECK_SECONDS

    def __init__(self):
        self.pending = None
        self.due_at = None
        self.candidate = None

    def due(self, now, active):
        if not active:
            self.pending = self.due_at = self.candidate = None
            return False
        if self.pending is not None:
            return False
        if self.due_at is None:
            self.due_at = now + self.seconds
        return now >= self.due_at

    def settle(self, now):
        self.pending = None
        self.due_at = now + self.seconds

    # One answer that differs can be a missed jack read or a monitor in standby, so a new pick
    # must come twice in a row before the output is rebuilt.
    def confirm(self, pick, active):
        if pick == active:
            self.candidate = None
            return False
        if pick != self.candidate:
            self.candidate = pick
            return False
        self.candidate = None
        return True

    def wait(self, now):
        return None if self.pending is not None or self.due_at is None else self.due_at - now
