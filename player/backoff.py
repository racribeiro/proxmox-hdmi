MAX_BACKOFF_SECONDS = 300


def retry_delay(base, failures):
    """Seconds to wait after the `failures`-th consecutive failure: `base`, doubling up to the cap."""
    return min(base * 2 ** min(failures - 1, 20), MAX_BACKOFF_SECONDS)
