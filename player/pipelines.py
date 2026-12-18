CHANNEL = "hdmi"
PREVIEW_WIDTH = 640

SINK = f"intervideosink channel={CHANNEL}"


def _caps(width, height, framerate):
    return f"video/x-raw,format=BGRx,width={width},height={height},framerate={framerate}"


# kmssink's driver-name and bus-id are only set when given: with neither, libdrm opens the
# first KMS device, which is right on a single-GPU host. skip-vsync exists for drivers that
# never deliver page-flip events (nvidia-drm); i915 and amdgpu do, so it stays off by default.
def display_description(preview_dir, width=1920, height=1080, driver=None, bus_id=None, skip_vsync=False, preview_fps=2):
    preview_height = round(PREVIEW_WIDTH * height / width / 2) * 2
    sink = "kmssink"
    if driver:
        sink += f" driver-name={driver}"
    if bus_id:
        sink += f" bus-id={bus_id}"
    sink += " sync=false"
    if skip_vsync:
        sink += " skip-vsync=true"
    return (
        f"intervideosrc channel={CHANNEL} "
        f"! {_caps(width, height, '30/1')} ! tee name=t "
        f"t. ! queue max-size-buffers=2 leaky=downstream ! {sink} "
        f"t. ! queue max-size-buffers=1 leaky=downstream ! videorate drop-only=true max-rate={preview_fps} "
        f"! videoscale ! video/x-raw,width={PREVIEW_WIDTH},height={preview_height} ! jpegenc quality=70 "
        f"! multifilesink location={preview_dir}/%06d.jpg max-files=4"
    )


# Callers must pass values through server.validate first: Gst.parse_launch reads the same
# syntax as gst-launch, so an unvalidated URI or file name could add elements.
# uridecodebin picks a VA-API decoder (va*dec) when the driver works and libav otherwise;
# videoconvert maps VA frames to system memory, so the same description runs either way.
def source_description(source, images_dir, width=1920, height=1080):
    kind = source["kind"]
    if kind == "stream":
        return (
            f"uridecodebin name=d uri={source['uri']} "
            f"d. ! videoconvert ! videoscale ! video/x-raw,format=BGRx,width={width},height={height} ! {SINK} "
            f"d. ! audioconvert ! fakesink async=false sync=false"
        )
    if kind == "image":
        return (
            f"filesrc location={images_dir / source['name']} ! decodebin ! imagefreeze is-live=true "
            f"! videoconvert ! videoscale add-borders=true "
            f"! {_caps(width, height, '5/1')},pixel-aspect-ratio=1/1 "
            f"! {SINK}"
        )
    return (
        f"videotestsrc pattern=black is-live=true "
        f"! {_caps(width, height, '1/1')} ! {SINK}"
    )
