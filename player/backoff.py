MAX_BACKOFF_SECONDS = 300
# A source that fails sooner than this after coming up is flapping: its backoff keeps growing.
STABLE_PLAY_SECONDS = 60


def retry_delay(base, failures):
    """Seconds to wait after the `failures`-th consecutive failure: `base`, doubling up to the cap."""
    return min(base * 2 ** min(failures - 1, 20), MAX_BACKOFF_SECONDS)
