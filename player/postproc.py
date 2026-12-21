import os

PROBE_SECONDS = 5


# vapostproc takes only the driver's VPP surface formats, so videoconvert goes first: it passes
# those through (VA frames stay in VAMemory) and converts the rest, such as libav's I420_10LE or
# Y444. Caps without memory:VAMemory make vapostproc download its result, because
# intervideosink takes system memory only. Without a fixed pixel-aspect-ratio the scaler fits any
# shape by changing the PAR, which kmssink ignores, so a 4:3 or vertical video would be stretched.
def scale_chain(width, height, gpu):
    caps = f"video/x-raw,format=BGRx,width={width},height={height},pixel-aspect-ratio=1/1"
    if gpu:
        return f"videoconvert ! vapostproc add-borders=true ! {caps}"
    return f"videoconvert ! videoscale add-borders=true ! {caps}"


# vapostproc registers only with a VA driver and device, but registration does not prove the
# chain runs: a short test clip through the real chain does. gst is the Gst module.
def gpu_postproc(gst, width, height, env=os.environ):
    if env.get("PLAYER_VA_POSTPROC") == "0":
        return False
    description = (
        "videotestsrc num-buffers=2 ! video/x-raw,format=I420,width=64,height=48,pixel-aspect-ratio=1/1 "
        f"! {scale_chain(width, height, True)} ! fakesink"
    )
    try:
        pipe = gst.parse_launch(description)
    except Exception as error:
        print(f"vapostproc unusable: {error}", flush=True)
        return False
    try:
        pipe.set_state(gst.State.PLAYING)
        message = pipe.get_bus().timed_pop_filtered(
            PROBE_SECONDS * gst.SECOND, gst.MessageType.ERROR | gst.MessageType.EOS
        )
    finally:
        pipe.set_state(gst.State.NULL)
    if message is not None and message.type == gst.MessageType.EOS:
        return True
    reason = message.parse_error()[0].message if message is not None else f"no EOS in {PROBE_SECONDS} s"
    print(f"vapostproc unusable: {reason}", flush=True)
    return False
