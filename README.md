# proxmox-hdmi-player

Shows network streams, YouTube videos, uploaded videos, and images on the physical HDMI/DP output of an x86 Proxmox VE server, chosen from a web page that also shows a preview of what is on screen. A port of thor-hdmi-player.

- Streams (rtsp, rtspt for RTSP over TCP, rtsps, http(s), udp, srt, rtmp) are decoded by `uridecodebin`, which picks a hardware decoder when one works (VA-API `va*dec` on Intel and AMD, NVDEC `nv*dec` on NVIDIA) and the libav software decoder otherwise, then converted and scaled to the output resolution (1920x1080 by default) with letterboxing, on the GPU through VA-API `vapostproc` when it is available and by `videoconvert`/`videoscale` on the CPU otherwise.
- YouTube links (`{"kind": "youtube", "url": "https://…"}`) are resolved by yt-dlp into separate video and audio tracks (H.264 video when available and M4A audio up to 1080p, or one combined track) and streamed directly through the player, see [YouTube](#youtube).
- Loop: a stream, a YouTube video or an uploaded MP4 can be marked "Loop" (`"loop": true` in `POST /api/source` and in saved streams; uploaded MP4s loop when shown from the page); at end of stream, e.g. a recording served over http(s), the source seeks back to the start, or is rebuilt at once if it cannot seek, without waiting or counting a restart. A source that ends again within 1 s takes the normal retry path.
- Buffering: while an http(s) source (including both YouTube tracks) refills its buffer, the source pipeline is paused, and it plays again once every track is full, logged as `source: buffering` and `source: buffered, playing`. The display and audio pipelines keep running meanwhile: the last frame stays on screen with a "Buffering" marker in the top right corner (also in the web page preview), and `buffering` in `/api/state` is true, which the page shows instead of "playing". The display holds the last frame of a paused source for 35 s (`HOLD_NS` in `player/pipelines.py`, `STALL_SECONDS` plus 5 s) instead of the default 1 s before it goes black. A source that is stopped, switched or failed still leaves the screen black at once, since its pipeline is torn down; one that hangs without an error or end of stream (a dead RTSP or http connection) freezes on its last frame, without the marker, for those 35 s before going black. A pause that lasts over 30 s (`STALL_SECONDS` in `player/buffering.py`) is treated as a source failure, logged as `source: stalled while buffering for 30 s`, and retried like an error. A live source (RTSP, UDP) is not paused for buffering.
- Images (JPEG, PNG) and videos (MP4) are uploaded through the page; images, videos and streams are letterboxed to the output resolution, and videos play with their sound.
- Saved streams: the page keeps a list of named stream addresses and YouTube links (up to 100, unique names) that can be added, edited, deleted and played with one click. The list is shared by every browser and kept in `./data/streams.json`; it is served by `GET/POST /api/streams` and `PUT/DELETE /api/streams/<id>` (`{"name", "kind": "stream"|"youtube", "uri", "loop"}`; `kind` defaults to `stream`).
- Audio: the sound of a stream, YouTube video or MP4 plays on an ALSA device, normally the HDMI/DP audio of the same output, see [Audio](#audio). Video-only media works as well and still reaches its end (which the loop needs).
- Output goes to the display through DRM/KMS (`kmssink`); "Blank the screen" shows black. The player opens the display once and keeps it open; a source switch only replaces the pipeline feeding it (through `intervideosink`/`intervideosrc`).
- The preview is the same frames, scaled to 640 pixels wide at 2 fps.
- The page asks once for the token in `player.env` and keeps it in the browser's local storage. A token that no longer matches is cleared and asked for again; while the player is unreachable the page keeps the token and retries every 3 seconds.

## Target and assumptions

- Proxmox VE 8/9 (Debian, x86_64) with a monitor on the host's physical output, which normally shows the text console (fbcon). The player takes the display over through DRM/KMS while it runs; the console is back when it stops.
- Intel iGPU (i915/xe) is the first-class path: Broadwell and newer, including current Core i9 Xe-class iGPUs, use VA-API through `intel-media-va-driver` (iHD), which libva picks on its own; leave `LIBVA_DRIVER_NAME` unset. Haswell and older need the legacy `i965-va-driver-shaders` package (in the image) and `LIBVA_DRIVER_NAME=i965`. Lunar Lake and newer run on the `xe` kernel driver, so `PLAYER_KMS_DRIVER` is `xe` there, not `i915`. AMD (amdgpu) works the same through `mesa-va-drivers`. Without a working VA-API driver, streams are decoded in software. NVIDIA is an optional, untested profile, see below.
- Recommended deployment: Docker inside a Proxmox LXC container with the GPU device nodes passed through (Proxmox discourages Docker on the host).
- The monitor must support the chosen resolution; `kmssink` does not rescale to another mode.
- The first local Proxmox VE 9.1 deployment ran in unprivileged CT 112 on Intel Haswell/i915 (before the current audio design): KMS, VA-API, the physical screen, HDMI audio and direct YouTube streaming were confirmed there. The current target is a host with a recent Core i9 iGPU, where nothing has run yet, see [docs/open-points.md](docs/open-points.md).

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

On a hardened host whose root umask is 0027 (set in `/etc/profile`), an unprivileged `pct create` fails while unpacking the template with `tar: /var/lib/lxc/<vmid>/rootfs: Cannot open: Permission denied`, because the container's root (uid 100000) cannot enter a 0750 directory. Remove the empty `/var/lib/lxc/<vmid>` it leaves and create the container with a normal umask, once: `sh -c 'umask 022; pct create <vmid> ...'`.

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
- `PLAYER_BIND` (default `0.0.0.0`, every interface): the IPv4 or IPv6 address the API listens on; anything else stops the player at startup. The API is plain HTTP and the bearer token travels in clear, so bind a management or LAN address, or put a reverse proxy with TLS in front.
- `PLAYER_KMS_DRIVER` and `PLAYER_KMS_BUS_ID`: optional, passed to `kmssink` only when set. With neither, the first KMS device is used. `PLAYER_KMS_DRIVER=i915` selects the Intel card whatever its `cardN` number; add `PLAYER_KMS_BUS_ID=pci:0000:00:02.0` to pin one GPU when the host has several.
- Output resolution: `PLAYER_WIDTH` and `PLAYER_HEIGHT`, when either is set, give the size as is (for example 1920x1080 on a 4K monitor to save CPU; the monitor must support it). Otherwise the size is read from a connected connector: a `mode` file holding a size such as `3840x2160` in `/host-drm` (compose mounts the host's `/mnt/host-hdmi` there; the host has to write `status` and `mode`) or in `/sys/class/drm/card*-*`, else the first line (the preferred mode) of the `modes` file next to a `status` that reads `connected`. With several connected connectors the first in sorted path order wins; a line that is not `<width>x<height>`, such as interlaced `1920x1080i`, is ignored. With nothing detected the size is 1920x1080. A 4K output works the same way; the convert and scale to 3840x2160 runs on the GPU when `vapostproc` is available, see `PLAYER_VA_POSTPROC`.
- `PLAYER_VA_POSTPROC` (default on): the video branch of streams, uploaded videos and YouTube converts, scales and letterboxes with `videoconvert ! vapostproc` when that element is registered and the test passes (it needs a working VA-API driver and render device); at startup a short test clip runs through the GPU chain, and any failure or a 5 s timeout selects the CPU chain, with the reason printed; the result is logged (`video convert and scale: vapostproc` or `software`) and fixed until restart. `PLAYER_VA_POSTPROC=0` forces the CPU chain, for example if the GPU path misbehaves. On one core, software convert and scale measured about 10-14% of the core for 1080p to 1080p and about 55-60% for 1080p to 4K, and the 4K display side adds about 20%. The saving at 4K is expected but unmeasured on hardware: with system-memory output `vapostproc` reads back the full 4K BGRx frame (about 1 GB/s) and libav frames are uploaded. Still images always use the CPU chain.
- `PLAYER_KMS_SKIP_VSYNC=1`: only for drivers that never deliver page-flip events (nvidia-drm); off on i915 and amdgpu.
- `PLAYER_AUDIO`, `AUDIO_GID`, `PLAYER_AUDIO_DEVICE`, `PLAYER_AV_OFFSET_MS`: see [Audio](#audio).
- `POST /api/source` accepts `start_seconds` and `duration_seconds` for a YouTube URL or uploaded MP4 to play a highlight. For example, `{"kind":"youtube","url":"https://www.youtube.com/watch?v=…","start_seconds":47.5,"duration_seconds":12}` plays 12 seconds from 00:47.5. YouTube downloads only the selected section; uploaded MP4 highlights are cut to a temporary file. The player stops at the final frame. Highlights are limited to 300 seconds.
- `LIBVA_DRIVER_NAME=i965`: only for Haswell and older Intel GPUs.
- `GST_PLUGIN_FEATURE_RANK`: forces a decoder, for example `vah264dec:NONE,vah265dec:NONE` for software decoding, or `avdec_h264:MAX` to prefer libav.

Uploaded JPG, PNG, and MP4 files (up to 100 MB each, rejected with 400 when their first bytes do not match the extension) and the last chosen source are kept in `./data`.

### Non-root container

The player runs as `player` (uid/gid 1000), not as root. Its only writable paths are `/data` (the bind-mounted `./data`: `images/`, `state.json`, `audio.json`, `streams.json`), `/run/preview` (tmpfs) and its home directory (GStreamer registry, yt-dlp cache; lost when the container is recreated). Access to `/dev/dri` and `/dev/snd` comes from the numeric gids in `VIDEO_GID`, `RENDER_GID` and `AUDIO_GID`, added with compose `group_add`; they must be the gids the device nodes have inside the LXC (the `gid=` of `pct set -devN`), which differ per host, not the group names of the image. The NVIDIA profile uses the same `group_add` for `/dev/dri` and should need no further change (untested, see [docs/open-points.md](docs/open-points.md)).

`./data` must belong to uid 1000, and the files the player writes there are mode 0600, so a `./data` from an earlier root deployment is unreadable to the new user until its owner is changed. `make start` (and so `make update` and `make deploy`) does that: run as root, as it normally is in the LXC, it creates `data/` and runs `chown -R 1000:1000 data`; run as another user, it stops before starting the container and names the command to run:

```sh
sudo chown -R 1000:1000 data
```

A player that cannot write `./data` exits at startup with `PermissionError` in `make logs`.

A wrong device gid used to be masked, since root in the container bypasses file permissions; as uid 1000 it is an error. Compare the gids that `make check-gpu` and `make check-audio` list for the device nodes with `VIDEO_GID`, `RENDER_GID` and `AUDIO_GID` in `player.env`: a mismatch shows as "Permission denied" from `kmssink` or `alsasink`, or as a libav decoder where VA-API was expected.

## Audio

Sound goes out through ALSA (`alsasink`) to one device, chosen on the page ("Audio output") or with `GET/PUT /api/audio`; the choice is kept in `./data/audio.json` and overrides `PLAYER_AUDIO_DEVICE`. The volume (0 to 100, default 100) is set with the slider next to the device selector or with `PUT /api/audio` and `{"volume": 40}` (a device and a volume can be sent together); `GET` reports it as `volume`. It applies at once, without interrupting the sound, and is kept in the same file, so it survives a device switch and a restart. The Mute button next to the slider (or `PUT /api/audio` with `{"mute": true}`, a real JSON boolean) silences the output without changing the volume level, applies at once, is kept in the same file, and is reported as `mute`.

- `auto` (the default) is the first HDMI/DP playback device, ones whose jack reports a connected display first. `none` mutes. Any playback PCM listed by `aplay -l` can be chosen, as `hw:CARD=<id>,DEV=<n>` (or `plughw:` for rate and format conversion). While `auto` is selected the choice is made again every 10 s (one `aplay -l` and one `amixer` per card), and the audio output is rebuilt on the new device once two checks in a row agree on it, so plugging in a monitor is picked up within about 20 s. An explicit device is never re-checked.
- The audio pipeline is separate from the video: a missing or busy device shows as an error in the page and is retried every 5 seconds, and never interrupts the picture.
- Sound is converted to 48 kHz stereo 16-bit. AC3/DTS passthrough is not supported. `PLAYER_AV_OFFSET_MS` (default 0) shifts the video later when positive and the audio later when negative.
- `make start` adds `compose.audio.yaml` (`/dev/snd` and the group `AUDIO_GID`, default 29) when the host has `/dev/snd`; `PLAYER_AUDIO=0` in `player.env` leaves it out. `make check-audio` lists the devices and HDMI jack state seen in the container; an empty list means `/dev/snd` did not reach it.

Proxmox side: the HDMI audio PCMs are on the same GPU (or on the motherboard codec) as the display. Find the card on the host with `aplay -l` and `ls -l /dev/snd/by-path/`, then pass its control node and the playback PCMs into the container, with the group the container's audio group has:

```sh
pct set <vmid> -dev2 /dev/snd/controlC0,gid=29 -dev3 /dev/snd/pcmC0D3p,gid=29 -dev4 /dev/snd/pcmC0D7p,gid=29
```

The first deployment (CT 112) used card 1, device 3 (the `hw:HDMI,3` device), with the entries `-devN /dev/snd/controlC1,gid=29 -devN /dev/snd/hwC1D0,gid=29 -devN /dev/snd/pcmC1D3p,gid=29`; `compose.audio.yaml` passes whatever `/dev/snd` holds in the container, so no node list is needed there, and `auto` finds that device by name (or set `PLAYER_AUDIO_DEVICE=hw:HDMI,3`). Card numbers can change after a kernel or BIOS update; check `aplay -l` again if sound stops.

`AUDIO_GID` in `player.env` must match that `gid`. With older PVE, use `lxc.cgroup2.devices.allow: c 116:* rwm` and `lxc.mount.entry: /dev/snd dev/snd none bind,optional,create=dir` in `/etc/pve/lxc/<vmid>.conf` instead. HDMI audio only works while the card is not used by the host's own sound server (PipeWire/PulseAudio hold it open on a desktop, so a headless host is simplest).

## YouTube

Paste an HTTPS YouTube watch, short, live or `youtu.be` link in the YouTube panel (or save it as a preset) to play it on HDMI. Only `youtube.com`, `www.`/`m.`/`music.youtube.com` and `youtu.be` links are accepted.

- The player runs `yt-dlp -g` (pinned in the image, checked against its release checksum) to get the direct media addresses, then streams them without downloading the whole video: MP4 video up to 1080p (H.264 preferred, other MP4 codecs as a fallback) and M4A audio as two decoders feeding the same video and audio branches as a stream, or one combined track. Every address yt-dlp prints must be a plain `https://` URL; anything else is refused before it reaches the pipeline.
- The lookup runs on a helper thread, not on the request or on the thread that drives the pipelines, and is stopped after 45 seconds; at most one lookup runs at a time, so choosing another YouTube source kills the previous lookup's `yt-dlp`. Only `https://` links made of plain URL characters are passed to `yt-dlp`, restricted to its YouTube extractor. Meanwhile the page shows "looking up the media address" and other sources can be chosen; a lookup that ends after another source was chosen is dropped.
- The addresses expire after some hours, so every retry and every rebuild looks the link up again; a loop that seeks back to the start keeps them. A YouTube source that fails to start, ends or errors is retried with a growing wait, to spare the lookups: `RETRY_SECONDS` (5 seconds) after the first failure, doubling after each further one up to 300 seconds, and logged as "source: retrying in 40 s". The wait starts over once the source has played for 60 seconds, or when another source is chosen; a source that fails sooner after it comes up keeps the growing wait.
- A stream, YouTube or uploaded video source that is not set to loop and reaches its end is started again after `RETRY_SECONDS` (5 seconds; a YouTube video backs off as above) and counted as a restart; tick "Loop" to replay it from the start instead.
- The container needs internet access. YouTube changes its delivery often: when lookups start failing, bump the yt-dlp version and its SHA-256 (from the release's `SHA2-256SUMS`) in the `Dockerfile` and run `make start`.

## NVIDIA (optional, untested)

`PLAYER_GPU=nvidia` in `player.env` (or `make start GPU=nvidia`) adds `compose.nvidia.yaml`: the nvidia runtime, `NVIDIA_DRIVER_CAPABILITIES=video,compute,utility`, `PLAYER_KMS_DRIVER=nvidia-drm` and skip-vsync. Decoding then uses `nvh264dec`/`nvh265dec` (gst-plugins-bad `nvcodec`), selected by rank; set `GST_PLUGIN_FEATURE_RANK=nvh264dec:MAX,nvh265dec:MAX` if VA-API wins instead. The host needs the NVIDIA driver with `nvidia-drm.modeset=1` and the NVIDIA container toolkit. In a Proxmox container the NVIDIA nodes (`/dev/nvidia0`, `nvidiactl`, `nvidia-uvm`, `nvidia-uvm-tools`, `nvidia-caps/*`) are passed with more `-devN` entries and the container needs the same driver userspace version as the host.

## Tests

```sh
python3 -m unittest discover -s tests
```

Known issues and follow-ups are listed in [docs/open-points.md](docs/open-points.md).
