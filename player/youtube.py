import re
import subprocess
from urllib.parse import urlparse, urlsplit

HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
MAX_PAGE_URL = 2048
FORMAT = "bestvideo[ext=mp4][height<=360]+bestaudio[ext=m4a]/best[height<=360]"
# yt-dlp normally answers in a few seconds; this bounds a hung extractor or network.
TIMEOUT_SECONDS = 45
DIRECT_URL_RE = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@$&=+%,;-]+$")


def clean_page_url(value):
    url = str(value or "").strip()
    try:
        parsed = urlparse(url)
        ok = parsed.scheme == "https" and parsed.hostname in HOSTS and bool(parsed.path)
    except ValueError:
        ok = False
    if not ok or len(url) > MAX_PAGE_URL or any(ord(char) < 33 or ord(char) == 127 for char in url):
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
def media_uris(page_url, run=subprocess.run):
    try:
        result = run(
            ["yt-dlp", "--ignore-config", "--no-warnings", "--no-playlist", "-f", FORMAT, "-g", "--", page_url],
            check=True,
            capture_output=True,
            text=True,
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
