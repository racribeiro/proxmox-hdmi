import hashlib
import subprocess
import uuid
from pathlib import Path

import youtube
from buffering import STALL_SECONDS
from postproc import scale_chain

CHANNEL = "hdmi"
# The element name the engine looks up to show or hide the buffering marker.
MARKER = "marker"
MARKER_PNG = Path(__file__).with_name("static") / "buffering.png"
# intervideosrc holds the last frame this long after the source stops sending, then outputs black.
# A buffering pause pauses the source for up to STALL_SECONDS, so the picture has to outlast it, with
# room for the frames still in the pipeline when it began. A source that is torn down (stop, switch,
# failure) still goes black at once; one that hangs without an error holds its last frame this long.
HOLD_NS = round((STALL_SECONDS + 5) * 1_000_000_000)
# Marker size and margin as fractions of the output, so it reads the same at 1080p and 4K.
MARKER_WIDTH_RATIO = 1 / 8
MARKER_ASPECT = 3 / 10
MARKER_MARGIN_RATIO = 1 / 27
PREVIEW_WIDTH = 640
# The uridecodebin names in a source description; the engine links each one's pads.
DECODERS = ("d", "a")

SINK = f"intervideosink channel={CHANNEL}"
# The sink names the engine's teardown looks up, so it can stop them before the rest of a pipeline.
VIDEO_SINK = "vsink"
AUDIO_SINK = "asink"
# The element name the engine looks up to set the volume.
VOLUME = "vol"
# Fixed, so the output pipeline never renegotiates when the source's audio changes.
AUDIO_CAPS = "audio/x-raw,format=S16LE,rate=48000,channels=2,layout=interleaved"


def _caps(width, height, framerate):
    return f"video/x-raw,format=BGRx,width={width},height={height},framerate={framerate}"


def _timestamp(seconds):
    hours, remainder = divmod(seconds, 3600)
    minutes, remainder = divmod(remainder, 60)
    return f"{int(hours):02}:{int(minutes):02}:{remainder:06.3f}"


def _highlight_path(source, images_dir):
    start = source.get("start_seconds", 0)
    duration = source["duration_seconds"]
    fingerprint = hashlib.sha256(f"{source['kind']}:{source.get('url', source.get('name'))}:{start}:{duration}".encode()).hexdigest()[:16]
    cache_dir = images_dir.parent / "highlights"
    cache_dir.mkdir(parents=True, exist_ok=True)
    output = cache_dir / f"highlight-{fingerprint}.mp4"
    if output.is_file() and output.stat().st_size:
        return output
    temporary = cache_dir / f"highlight-{fingerprint}-{uuid.uuid4().hex}.part.mp4"

    try:
        if source["kind"] == "youtube":
            section = f"*{_timestamp(start)}-{_timestamp(start + duration)}"
            command = [
                "yt-dlp", "--ignore-config", "--no-warnings", "--no-playlist", "--use-extractors", "youtube",
                "--force-overwrites", "--download-sections", section, "--force-keyframes-at-cuts",
                "-f", youtube.FORMAT, "--merge-output-format", "mp4", "-o", str(temporary), "--", source["url"],
            ]
        else:
            command = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(start), "-i", str(images_dir / source["name"]), "-t", str(duration),
                "-map", "0:v:0", "-map", "0:a?", "-threads", "1", "-filter_threads", "1",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", str(temporary),
            ]
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=max(60, duration * 4))
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise ValueError(f"highlight could not be prepared: {str(detail)[-300:].strip()}") from None
    if not output.is_file() or output.stat().st_size == 0:
        candidate = temporary
        if not candidate.is_file() or candidate.stat().st_size == 0:
            raise ValueError("highlight preparation produced no video")
        candidate.replace(output)
    return output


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
    marker_width = round(width * MARKER_WIDTH_RATIO)
    marker = (
        f"gdkpixbufoverlay name={MARKER} location=\"{MARKER_PNG}\" alpha=0 overlay-width={marker_width} "
        f"overlay-height={round(marker_width * MARKER_ASPECT)} "
        f"offset-x=-{round(height * MARKER_MARGIN_RATIO)} offset-y={round(height * MARKER_MARGIN_RATIO)}"
    )
    return (
        f"intervideosrc channel={CHANNEL} timeout={HOLD_NS} "
        f"! {_caps(width, height, '30/1')} ! {marker} ! tee name=t "
        f"t. ! queue max-size-buffers=2 leaky=downstream ! {sink} "
        f"t. ! queue max-size-buffers=1 leaky=downstream ! videorate drop-only=true max-rate={preview_fps} "
        f"! videoscale ! video/x-raw,width={PREVIEW_WIDTH},height={preview_height} ! jpegenc quality=70 "
        f"! multifilesink location={preview_dir}/%06d.jpg max-files=4"
    )


def _branches(width, height, av_offset_ms, gpu_scale):
    video_sink, audio_sink = SINK, f"interaudiosink channel={CHANNEL} async=false"
    if av_offset_ms > 0:
        video_sink += f" ts-offset={av_offset_ms * 1_000_000}"
    elif av_offset_ms < 0:
        audio_sink += f" ts-offset={-av_offset_ms * 1_000_000}"
    video_sink += f" name={VIDEO_SINK}"
    audio_sink += f" name={AUDIO_SINK}"
    return {
        "video": f"{scale_chain(width, height, gpu_scale)} ! {video_sink}",
        "audio": f"audioconvert ! audioresample ! {AUDIO_CAPS} ! {audio_sink}",
        "discard": "fakesink sync=false async=false",
    }


# Callers must pass values through server.validate first: Gst.parse_launch reads the same
# syntax as gst-launch, so an unvalidated URI or file name could add elements.
# uridecodebin picks a VA-API decoder (va*dec) when the driver works and libav otherwise;
# videoconvert maps VA frames to system memory, so the same description runs either way.
# A decoded source returns its decode branches apart: the engine links each one when a
# uridecodebin exposes the matching pad, so media without audio (or without video) still ends
# cleanly. A positive av_offset_ms delays the video, a negative one the audio.
# gpu_scale moves the video branch's convert and scale onto vapostproc; the caller decides it once,
# at startup. Image sources stay on the software chain: one still frame at 5 fps.
# A YouTube link is resolved here by yt-dlp, which is slow: the engine calls this off its worker.
def source_description(source, images_dir, width=1920, height=1080, av_offset_ms=0, resolve_youtube=youtube.media_uris, gpu_scale=False):
    kind = source["kind"]
    if kind == "stream":
        return f"uridecodebin name=d uri={source['uri']}", _branches(width, height, av_offset_ms, gpu_scale)
    if kind == "video":
        path = _highlight_path(source, images_dir) if source.get("duration_seconds") is not None else images_dir / source["name"]
        return f"uridecodebin name=d uri={path.as_uri()}", _branches(width, height, av_offset_ms, gpu_scale)
    if kind == "youtube":
        if source.get("duration_seconds") is not None:
            path = _highlight_path(source, images_dir)
            return f"uridecodebin name=d uri={path.as_uri()}", _branches(width, height, av_offset_ms, gpu_scale)
        uris = resolve_youtube(source["url"])
        desc = " ".join(f"uridecodebin name={name} uri={uri}" for name, uri in zip(DECODERS, uris))
        return desc, _branches(width, height, av_offset_ms, gpu_scale)
    if kind == "image":
        return (
            f"filesrc location={images_dir / source['name']} ! decodebin ! imagefreeze is-live=true "
            f"! videoconvert ! videoscale add-borders=true "
            f"! {_caps(width, height, '5/1')},pixel-aspect-ratio=1/1 "
            f"! {SINK} name={VIDEO_SINK}"
        ), None
    return (
        f"videotestsrc pattern=black is-live=true "
        f"! {_caps(width, height, '1/1')} ! {SINK} name={VIDEO_SINK}"
    ), None


def branch_for(caps_name, linked):
    for kind in ("video", "audio"):
        if caps_name.startswith(f"{kind}/x-raw") and kind not in linked:
            return kind
    return "discard"


# The ALSA device is set as a property by the engine, never written into this string.
# The volume element starts at full level; the engine sets the wanted one before the pipeline plays.
# provide-clock=false keeps every pipeline on the system clock, so alsasink absorbs the
# sound card's drift instead of the audio clock pulling the pipeline away from the video.
def audio_output_description():
    return (
        f"interaudiosrc channel={CHANNEL} ! {AUDIO_CAPS} ! audioconvert ! audioresample "
        f"! volume name={VOLUME} ! alsasink name=out provide-clock=false"
    )
