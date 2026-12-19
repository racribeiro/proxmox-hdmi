# proxmox-hdmi-player

Shows a stream or an image on the physical HDMI/DP output of an x86 Proxmox VE server, chosen from a web page that also shows a preview of what is on screen. A port of thor-hdmi-player.

- Streams (rtsp, rtspt for RTSP over TCP, rtsps, http(s), udp, srt, rtmp) are decoded by `uridecodebin`, which picks a hardware decoder when one works (VA-API `va*dec` on Intel and AMD, NVDEC `nv*dec` on NVIDIA) and the libav software decoder otherwise, then converted and scaled to the output resolution (1920x1080 by default).
- Loop: a stream can be marked "Loop" (`"loop": true` in `POST /api/source` and in saved streams); at end of stream, e.g. a recording served over http(s), the source seeks back to the start, or is rebuilt at once if it cannot seek, without waiting or counting a restart. A source that ends again within 1 s takes the normal retry path.
- Images (JPEG, PNG) are uploaded through the page and letterboxed to the output resolution.
- Saved streams: the page keeps a list of named stream addresses (up to 100, unique names) that can be added, edited, deleted and played with one click. The list is shared by every browser and kept in `./data/streams.json`; it is served by `GET/POST /api/streams` and `PUT/DELETE /api/streams/<id>`.
- Audio: the sound of a stream plays on an ALSA device, normally the HDMI/DP audio of the same output, see [Audio](#audio). Video-only media works as well and still reaches its end (which the loop needs).
- Output goes to the display through DRM/KMS (`kmssink`); "Blank the screen" shows black. The player opens the display once and keeps it open; a source switch only replaces the pipeline feeding it (through `intervideosink`/`intervideosrc`).
- The preview is the same frames, scaled to 640 pixels wide at 2 fps.
- The page asks once for the token in `player.env` and keeps it in the browser's local storage.

## Target and assumptions

- Proxmox VE 8/9 (Debian, x86_64) with a monitor on the host's physical output, which normally shows the text console (fbcon). The player takes the display over through DRM/KMS while it runs; the console is back when it stops.
- Intel iGPU (i915/xe) is the first-class path: decode through VA-API (`intel-media-va-driver`). AMD (amdgpu) works the same through `mesa-va-drivers`. Without a working VA-API driver, streams are decoded in software. NVIDIA is an optional, untested profile, see below.
- Recommended deployment: Docker inside a Proxmox LXC container with the GPU device nodes passed through (Proxmox discourages Docker on the host).
- The monitor must support the chosen resolution; `kmssink` does not rescale to another mode.
- Nothing here has run on Proxmox hardware yet, see [docs/open-points.md](docs/open-points.md).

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
- `PLAYER_WIDTH` and `PLAYER_HEIGHT` (default 1920x1080).
- `PLAYER_KMS_SKIP_VSYNC=1`: only for drivers that never deliver page-flip events (nvidia-drm); off on i915 and amdgpu.
- `PLAYER_AUDIO`, `AUDIO_GID`, `PLAYER_AUDIO_DEVICE`, `PLAYER_AV_OFFSET_MS`: see [Audio](#audio).
- `GST_PLUGIN_FEATURE_RANK`: forces a decoder, for example `vah264dec:NONE,vah265dec:NONE` for software decoding, or `avdec_h264:MAX` to prefer libav.

Uploaded images and the last chosen source are kept in `./data`.

## Audio

Sound goes out through ALSA (`alsasink`) to one device, chosen on the page ("Audio output") or with `GET/PUT /api/audio`; the choice is kept in `./data/audio.json` and overrides `PLAYER_AUDIO_DEVICE`.

- `auto` (the default) is the first HDMI/DP playback device, ones whose jack reports a connected display first. `none` mutes. Any playback PCM listed by `aplay -l` can be chosen, as `hw:CARD=<id>,DEV=<n>` (or `plughw:` for rate and format conversion). `auto` is resolved when the audio pipeline is built, not on hotplug: pick the device again or restart after plugging a monitor.
- The audio pipeline is separate from the video: a missing or busy device shows as an error in the page and is retried every 5 seconds, and never interrupts the picture.
- Sound is converted to 48 kHz stereo 16-bit. AC3/DTS passthrough and volume control are not supported. `PLAYER_AV_OFFSET_MS` (default 0) shifts the video later when positive and the audio later when negative.
- `make start` adds `compose.audio.yaml` (`/dev/snd` and the group `AUDIO_GID`, default 29) when the host has `/dev/snd`; `PLAYER_AUDIO=0` in `player.env` leaves it out. `make check-audio` lists the devices and HDMI jack state seen in the container; an empty list means `/dev/snd` did not reach it.

Proxmox side: the HDMI audio PCMs are on the same GPU (or on the motherboard codec) as the display. Find the card on the host with `aplay -l` and `ls -l /dev/snd/by-path/`, then pass its control node and the playback PCMs into the container, with the group the container's audio group has:

```sh
pct set <vmid> -dev2 /dev/snd/controlC0,gid=29 -dev3 /dev/snd/pcmC0D3p,gid=29 -dev4 /dev/snd/pcmC0D7p,gid=29
```

`AUDIO_GID` in `player.env` must match that `gid`. With older PVE, use `lxc.cgroup2.devices.allow: c 116:* rwm` and `lxc.mount.entry: /dev/snd dev/snd none bind,optional,create=dir` in `/etc/pve/lxc/<vmid>.conf` instead. HDMI audio only works while the card is not used by the host's own sound server (PipeWire/PulseAudio hold it open on a desktop, so a headless host is simplest).

## NVIDIA (optional, untested)

`PLAYER_GPU=nvidia` in `player.env` (or `make start GPU=nvidia`) adds `compose.nvidia.yaml`: the nvidia runtime, `NVIDIA_DRIVER_CAPABILITIES=video,compute,utility`, `PLAYER_KMS_DRIVER=nvidia-drm` and skip-vsync. Decoding then uses `nvh264dec`/`nvh265dec` (gst-plugins-bad `nvcodec`), selected by rank; set `GST_PLUGIN_FEATURE_RANK=nvh264dec:MAX,nvh265dec:MAX` if VA-API wins instead. The host needs the NVIDIA driver with `nvidia-drm.modeset=1` and the NVIDIA container toolkit. In a Proxmox container the NVIDIA nodes (`/dev/nvidia0`, `nvidiactl`, `nvidia-uvm`, `nvidia-uvm-tools`, `nvidia-caps/*`) are passed with more `-devN` entries and the container needs the same driver userspace version as the host.

## Tests

```sh
python3 -m unittest discover -s tests
```

Known issues and follow-ups are listed in [docs/open-points.md](docs/open-points.md).
