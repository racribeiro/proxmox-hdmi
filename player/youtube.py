import re
import subprocess
import threading
from urllib.parse import urlparse, urlsplit

HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
MAX_PAGE_URL = 2048
FORMAT = (
    "bestvideo[ext=mp4][vcodec^=avc1][height<=1080]+bestaudio[ext=m4a]"
    "/bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]"
    "/best[height<=1080]"
)
# yt-dlp normally answers in a few seconds; this bounds a hung extractor or network.
TIMEOUT_SECONDS = 45
DIRECT_URL_RE = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@$&=+%,;-]+$")


class Superseded(subprocess.SubprocessError):
    def __str__(self):
        return "a newer lookup replaced this one"


_current = None
_current_lock = threading.Lock()


# A token holder can switch sources faster than yt-dlp answers; keeping one lookup in flight
# bounds the processes, and the one that is replaced fails as Superseded (its result is stale).
def run_exclusive(argv, timeout, popen=subprocess.Popen):
    global _current
    with _current_lock:
        if _current is not None:
            _current[0].kill()
            _current[1].set()
        proc = popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        mine = _current = (proc, threading.Event())
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    finally:
        with _current_lock:
            if _current is mine:
                _current = None
    if mine[1].is_set():
        raise Superseded()
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, stdout, stderr)
    return subprocess.CompletedProcess(argv, 0, stdout, stderr)


def clean_page_url(value):
    url = str(value or "").strip()
    try:
        parsed = urlparse(url)
        ok = parsed.scheme == "https" and parsed.hostname in HOSTS and bool(parsed.path)
    except ValueError:
        ok = False
    if not ok or len(url) > MAX_PAGE_URL or not DIRECT_URL_RE.fullmatch(url):
        raise ValueError("enter an HTTPS YouTube video URL")
    return url


# The media URLs come from yt-dlp, that is from YouTube, and are pasted into the description
# that Gst.parse_launch reads, so each one is checked and quoted here before it goes anywhere.
def gst_uri(url):
    if '"' in url or "\\" in url or not DIRECT_URL_RE.fullmatch(url) or urlsplit(url).scheme != "https":
        raise ValueError("YouTube returned an unsafe media URL")
    return f'"{url}"'


# Returns one quoted URI (video with audio) or two (video, then audio). Slow: callers keep it
# off the engine worker and off request threads.
def media_uris(page_url, run=run_exclusive):
    try:
        result = run(
            ["yt-dlp", "--ignore-config", "--no-warnings", "--no-playlist", "--use-extractors", "youtube", "-f", FORMAT, "-g", "--", page_url],
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"YouTube URL could not be resolved within {TIMEOUT_SECONDS} s") from None
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise ValueError(f"YouTube URL could not be resolved: {str(detail)[-300:].strip()}") from None
    urls = result.stdout.splitlines()
    if len(urls) not in (1, 2):
        raise ValueError("YouTube returned an unsupported media stream")
    return [gst_uri(url) for url in urls]
