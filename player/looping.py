# A source that ends again this soon after (re)starting is an empty or broken recording, not a loop.
MIN_LOOP_SECONDS = 1.0
# A server without Range support accepts our seek and then fails the stream a moment later.
SEEK_ERROR_SECONDS = 2.0


def eos_action(loop, seconds_since_start, seek):
    """What to do when the source pipeline reports end of stream.

    Returns "retry" (the normal error path: wait, count a restart), "seek" (the source is
    playing again from 0) or "rebuild" (start it again at once, no restart counted).
    `seek` is called only when looping is wanted, and returns whether the seek was accepted.
    """
    if not loop or seconds_since_start < MIN_LOOP_SECONDS:
        return "retry"
    return "seek" if seek() else "rebuild"


def error_action(loop, seconds_since_seek):
    """What to do when the source pipeline reports an error.

    `seconds_since_seek` is None unless this pipeline was rewound by us. An error right after
    our own seek is not a failing source: "rebuild" it at once. Anything else is "retry".
    """
    if loop and seconds_since_seek is not None and seconds_since_seek < SEEK_ERROR_SECONDS:
        return "rebuild"
    return "retry"
