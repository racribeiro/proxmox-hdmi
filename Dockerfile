FROM ubuntu:24.04

# VA-API drivers: intel-media-va-driver (iHD, universe) covers decode on Broadwell and newer;
# the -non-free variant (multiverse) only adds encode and HuC firmware features. mesa-va-drivers
# covers AMD (radeonsi). The gst-plugins-bad `va` plugin only registers its decoders when a
# working driver and device are present, so uridecodebin falls back to libav otherwise.
# The NVIDIA decoders (nvh264dec ...) are in the same plugins-bad package; their libraries
# (libcuda, libnvcuvid) are injected by the nvidia runtime, see compose.nvidia.yaml.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-tools gstreamer1.0-plugins-base \
      gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-libav ca-certificates \
      intel-media-va-driver mesa-va-drivers vainfo gstreamer1.0-alsa alsa-utils \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1

COPY player /app
WORKDIR /app
CMD ["python3", "/app/server.py"]
