import re
import subprocess
from urllib.parse import urlsplit

CHANNEL = "hdmi"
PREVIEW_WIDTH = 640

SINK = f"intervideosink channel={CHANNEL}"
YOUTUBE_FORMAT = "bestvideo[ext=mp4][height<=360]+bestaudio[ext=m4a]/best[height<=360]"
DIRECT_URL_RE = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@$&=+%,;-]+$")


def youtube_stream_urls(page_url):
    try:
        result = subprocess.run(
            ["yt-dlp", "--no-warnings", "--no-playlist", "-f", YOUTUBE_FORMAT, "-g", page_url],
            check=True,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise ValueError(f"YouTube URL could not be resolved: {detail[-300:].strip()}") from None
    urls = result.stdout.splitlines()
    if len(urls) not in (1, 2) or any(not DIRECT_URL_RE.fullmatch(url) or urlsplit(url).scheme != "https" for url in urls):
        raise ValueError("YouTube returned an unsupported media stream")
    return urls


def _gst_uri(uri):
    # Direct CDN URLs come from yt-dlp, but keep Gst.parse_launch metacharacters out.
    if '"' in uri or "\\" in uri:
        raise ValueError("YouTube returned an unsafe media URL")
    return f'"{uri}"'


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
def source_description(source, images_dir, width=1920, height=1080, audio_device="hw:HDMI,3"):
    kind = source["kind"]
    if kind == "stream":
        return (
            f"uridecodebin name=d uri={source['uri']} "
            f"d. ! videoconvert ! videoscale ! video/x-raw,format=BGRx,width={width},height={height} ! {SINK} "
            f"d. ! audioconvert ! audioresample ! alsasink device={audio_device}"
        )
    if kind == "image":
        return (
            f"filesrc location={images_dir / source['name']} ! decodebin ! imagefreeze is-live=true "
            f"! videoconvert ! videoscale add-borders=true "
            f"! {_caps(width, height, '5/1')},pixel-aspect-ratio=1/1 "
            f"! {SINK}"
        )
    if kind == "video":
        return (
            f"uridecodebin name=d uri={(images_dir / source['name']).as_uri()} "
            f"d. ! videoconvert ! videoscale ! video/x-raw,format=BGRx,width={width},height={height} ! {SINK} "
            f"d. ! audioconvert ! audioresample ! alsasink device={audio_device}"
        )
    if kind == "youtube":
        urls = youtube_stream_urls(source["url"])
        video_uri = _gst_uri(urls[0])
        audio_device = f"alsasink device={audio_device}"
        if len(urls) == 1:
            return (
                f"uridecodebin name=d uri={video_uri} "
                f"d. ! queue ! videoconvert ! videoscale ! video/x-raw,format=BGRx,width={width},height={height} ! {SINK} "
                f"d. ! queue ! audioconvert ! audioresample ! {audio_device}"
            )
        audio_uri = _gst_uri(urls[1])
        return (
            f"uridecodebin name=v uri={video_uri} "
            f"v. ! queue ! videoconvert ! videoscale ! video/x-raw,format=BGRx,width={width},height={height} ! {SINK} "
            f"uridecodebin name=a uri={audio_uri} "
            f"a. ! queue ! audioconvert ! audioresample ! {audio_device}"
        )
    return (
        f"videotestsrc pattern=black is-live=true "
        f"! {_caps(width, height, '1/1')} ! {SINK}"
    )
