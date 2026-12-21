FROM ubuntu:24.04

# VA-API drivers: intel-media-va-driver (iHD, universe) covers decode on Broadwell and newer and
# is what libva picks on its own; the -non-free variant (multiverse) only adds encode and HuC
# firmware features. i965-va-driver-shaders (multiverse) is only for Haswell and older, chosen
# with LIBVA_DRIVER_NAME=i965. mesa-va-drivers covers AMD (radeonsi). The gst-plugins-bad `va`
# plugin only registers its decoders when a working driver and device are present, so
# uridecodebin falls back to libav otherwise.
# The NVIDIA decoders (nvh264dec ...) are in the same plugins-bad package; their libraries
# (libcuda, libnvcuvid) are injected by the nvidia runtime, see compose.nvidia.yaml.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-tools gstreamer1.0-plugins-base \
      gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-libav ca-certificates \
      intel-media-va-driver i965-va-driver-shaders mesa-va-drivers vainfo gstreamer1.0-alsa alsa-utils ffmpeg curl \
 && rm -rf /var/lib/apt/lists/*

# yt-dlp resolves YouTube links. Pinned and checked against its release checksum; YouTube changes
# often, so bump both together (SHA2-256SUMS on the release page). The pure-Python release runs on
# the image's python3: the standalone yt-dlp_linux build unpacks its own runtime on every lookup and
# peaked near 150 MB against about 50 MB, which matters in a 384 MB container.
RUN curl -fsSL https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.12/yt-dlp -o /usr/local/bin/yt-dlp \
 && echo '64dc23fcd1838b1c085d20b4e60c63add7d8847f93348f58f28dc91ddf9a07cf  /usr/local/bin/yt-dlp' | sha256sum -c - \
 && chmod 0755 /usr/local/bin/yt-dlp

RUN yt-dlp --version

ENV PYTHONUNBUFFERED=1

# Runs as uid 1000. /dev/dri and /dev/snd access comes from compose group_add (the gids the device
# nodes have in the container), not from group membership in the image. The home directory holds
# the GStreamer registry and the yt-dlp cache; /data and /run/preview are the only other writable paths.
RUN userdel -r ubuntu \
 && useradd -m -u 1000 -s /usr/sbin/nologin player \
 && mkdir -p /data /run/preview \
 && chown player:player /data /run/preview

# COPY keeps the checkout's modes, and a clone made under a strict umask (0027 on hardened hosts)
# leaves the code unreadable to uid 1000.
COPY player /app
RUN chmod -R a+rX /app
WORKDIR /app
USER player
CMD ["python3", "/app/server.py"]
