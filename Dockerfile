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
      intel-media-va-driver i965-va-driver-shaders mesa-va-drivers vainfo gstreamer1.0-alsa alsa-utils curl \
 && rm -rf /var/lib/apt/lists/*

# yt-dlp resolves YouTube links. Pinned and checked against its release checksum; YouTube changes
# often, so bump both together (SHA2-256SUMS on the release page).
RUN curl -fsSL https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.12/yt-dlp_linux -o /usr/local/bin/yt-dlp \
 && echo '57fb976d662123be366065e364f0f4a8924007c2988c7b1ca3b309201333cc7a  /usr/local/bin/yt-dlp' | sha256sum -c - \
 && chmod 0755 /usr/local/bin/yt-dlp

RUN yt-dlp --version

ENV PYTHONUNBUFFERED=1

COPY player /app
WORKDIR /app
CMD ["python3", "/app/server.py"]
