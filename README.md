# proxmox-hdmi-player

Shows network streams, YouTube videos, uploaded videos, and images on the physical HDMI/DP output of an x86 Proxmox VE server, chosen from a web page that also shows a preview of what is on screen. A port of thor-hdmi-player.

- Streams (rtsp, rtspt for RTSP over TCP, rtsps, http(s), udp, srt, rtmp) are decoded by `uridecodebin`, which picks a hardware decoder when one works (VA-API `va*dec` on Intel and AMD, NVDEC `nv*dec` on NVIDIA) and the libav software decoder otherwise, then converted and scaled to the output resolution (1920x1080 by default).
- YouTube links are resolved to separate H.264 video and AAC audio tracks by yt-dlp and streamed directly through the player, up to 360p.
- Images (JPEG, PNG) are uploaded through the page and letterboxed to the output resolution.
- Saved streams: the page keeps a list of named stream addresses (up to 100, unique names) that can be added, edited, deleted and played with one click. The list is shared by every browser and kept in `./data/streams.json`; it is served by `GET/POST /api/streams` and `PUT/DELETE /api/streams/<id>`.
- Output goes to the display through DRM/KMS (`kmssink`); "Blank the screen" shows black. The player opens the display once and keeps it open; a source switch only replaces the pipeline feeding it (through `intervideosink`/`intervideosrc`).
- The preview is the same frames, scaled to 640 pixels wide at 2 fps.
- The page asks once for the token in `player.env` and keeps it in the browser's local storage.

## Target and assumptions

- Proxmox VE 8/9 (Debian, x86_64) with a monitor on the host's physical output, which normally shows the text console (fbcon). The player takes the display over through DRM/KMS while it runs; the console is back when it stops.
- Intel iGPU (i915/xe) is the first-class path: Broadwell and newer use VA-API (`intel-media-va-driver`). Haswell and older need the legacy `i965-va-driver-shaders` package and `LIBVA_DRIVER_NAME=i965`. AMD (amdgpu) works the same through `mesa-va-drivers`. Without a working VA-API driver, streams are decoded in software. NVIDIA is an optional, untested profile, see below.
- Recommended deployment: Docker inside a Proxmox LXC container with the GPU device nodes passed through (Proxmox discourages Docker on the host).
- The monitor must support the chosen resolution; `kmssink` does not rescale to another mode.
- The first local Proxmox VE 9.1 deployment is running in unprivileged CT 112 on Intel Haswell/i915. KMS, VA-API, the physical screen, and HDMI audio have been confirmed. Direct YouTube streaming is implemented in the player UI.

## Proxmox side (to be confirmed on the target host)

The display node and the render node go into the container with `pct set`. Find the right card first, since a host can have several and the numbering is not fixed (for example only `card1` and `renderD128`):

```sh
ls -l /dev/dri/by-path/                  # pci-0000:00:02.0-card -> ../card1, ...-render -> ../renderD128
cat /sys/class/drm/card*/device/uevent   # DRIVER=i915 / amdgpu and the PCI slot per card
stat -c '%n %G %g' /dev/dri/*            # group names and ids (video and render)
vainfo --display drm --device /dev/dri/renderD128   # on the host or in the container: expect VAProfile lines
```

```sh
pct set <vmid> -dev0 /dev/dri/card1,gid=44 -dev1 /dev/dri/renderD128,gid=992 -features nesting=1
```

`gid` is the group the device node gets inside the container, not the host's group: `VIDEO_GID` and `RENDER_GID` in `player.env` must match it (defaults 44 and 992); `nesting=1` lets Docker run in the container. The container can be privileged or unprivileged; with older PVE that lacks `-devN`, use `lxc.cgroup2.devices.allow: c 226:* rwm` and `lxc.mount.entry: /dev/dri dev/dri none bind,optional,create=dir` in `/etc/pve/lxc/<vmid>.conf` instead.

Conditions on the host:

- It must not boot with `nomodeset` (the kernel command line, `cat /proc/cmdline`).
- Nothing else may hold the display. A display manager such as `gdm` keeps DRM master on the card, and `kmssink` then fails with "Permission denied" or "Device or resource busy" (visible in the page's pipeline messages and `make logs`; the player retries every 5 seconds). Stopping it is a host change: `systemctl disable --now gdm`. Another container or VM that was given the same card (a renderer, say) cannot show on that output at the same time as the player.

Alternative: pass the GPU through to a VM (VFIO) and run the same container inside the VM. That gives the VM the whole GPU and its own console, at the cost of dedicating the card.

## Deploy

In the container (Docker and `make` installed):

```sh
git clone <repo> ~/proxmox-hdmi-player
cd ~/proxmox-hdmi-player
make generate-token
make start
make check-gpu
```

Open `http://<container>:8092/` and enter the token (`make get-token`). `make check-gpu` lists `/dev/dri` and runs `vainfo` on each render node in the container: a list of `VAProfileH264...` entries means hardware decode is available. `make stop` stops the player, `make update` pulls and restarts, and `make` lists all targets (logs, status, shell, tests, and `deploy`, `remote-logs` and `remote-ps` to manage the host over `ssh proxmox-hdmi-player` from a workstation; set `HOST=` and `DIR=` to change it). After `make generate-token` on a running player, run `make start` again.

Settings go in `player.env` (see `player.env.example`; `make generate-token` keeps them):

- `VIDEO_GID` and `RENDER_GID` (defaults 44 and 992): the group ids of the device nodes as seen inside the container, added to the container process.
- `PLAYER_KMS_DRIVER` and `PLAYER_KMS_BUS_ID`: optional, passed to `kmssink` only when set. With neither, the first KMS device is used. `PLAYER_KMS_DRIVER=i915` selects the Intel card whatever its `cardN` number; add `PLAYER_KMS_BUS_ID=pci:0000:00:02.0` to pin one GPU when the host has several.
- The player detects the active resolution from the connected DRM connector. `PLAYER_WIDTH` and `PLAYER_HEIGHT` are fallback values when the connector's active mode is not exposed to the container (default 1920x1080).
- `PLAYER_KMS_SKIP_VSYNC=1`: only for drivers that never deliver page-flip events (nvidia-drm); off on i915 and amdgpu.
- `PLAYER_AUDIO_DEVICE` selects the ALSA HDMI playback device (default `hw:HDMI,3`); pass its `/dev/snd` nodes through to the container and set `AUDIO_GID` to the host audio group when needed. Stream and MP4 audio is sent to ALSA; sources without audio continue without sound.
- Paste an HTTPS YouTube watch, short, live, or `youtu.be` link in the YouTube panel to play it on HDMI. The player resolves the link with yt-dlp and streams separate H.264 video (up to 360p) and AAC audio tracks without downloading the whole video. The container needs internet access; YouTube can change its delivery format or extraction requirements over time.
- `GST_PLUGIN_FEATURE_RANK`: forces a decoder, for example `vah264dec:NONE,vah265dec:NONE` for software decoding, or `avdec_h264:MAX` to prefer libav.

Uploaded JPG, PNG, and MP4 files (up to 100 MB each) and the last chosen source are kept in `./data`.

## NVIDIA (optional, untested)

`PLAYER_GPU=nvidia` in `player.env` (or `make start GPU=nvidia`) adds `compose.nvidia.yaml`: the nvidia runtime, `NVIDIA_DRIVER_CAPABILITIES=video,compute,utility`, `PLAYER_KMS_DRIVER=nvidia-drm` and skip-vsync. Decoding then uses `nvh264dec`/`nvh265dec` (gst-plugins-bad `nvcodec`), selected by rank; set `GST_PLUGIN_FEATURE_RANK=nvh264dec:MAX,nvh265dec:MAX` if VA-API wins instead. The host needs the NVIDIA driver with `nvidia-drm.modeset=1` and the NVIDIA container toolkit. In a Proxmox container the NVIDIA nodes (`/dev/nvidia0`, `nvidiactl`, `nvidia-uvm`, `nvidia-uvm-tools`, `nvidia-caps/*`) are passed with more `-devN` entries and the container needs the same driver userspace version as the host.

## Tests

```sh
python3 -m unittest discover -s tests
```

Known issues and follow-ups are listed in [docs/open-points.md](docs/open-points.md).
