# Open points

Known issues and follow-ups, most important first within each group. Remove an entry when it is fixed.

## Not yet verified

- **Nothing has run on the Core i9 target yet.** The Haswell deployment (CT 112) confirmed KMS, VA-API, the screen and HDMI audio with the earlier in-pipeline audio. On the i9 host check: `vainfo` picks iHD without `LIBVA_DRIVER_NAME` and lists H.264/HEVC/AV1 decode (Ubuntu 24.04 ships intel-media-driver 24.1, which may predate Lunar/Arrow Lake support); the kernel driver is `i915` or `xe` (`PLAYER_KMS_DRIVER`); `kmssink` at 3840x2160 and the CPU cost of converting every frame at that size; that `auto` finds the HDMI PCM (card 1, device 3 on the first host) and that `hw:` accepts S16LE/48 kHz.
- **YouTube extractor coverage is limited.** A public Blender Foundation video was verified over the direct streaming path at up to 360p (the cap is now 1080p, not yet checked on hardware), with audio played inside the source pipeline; the current two-decoder pipeline feeding the shared audio output has only run on local files in the container. Private, age-restricted, live and member-only videos have not been checked. fbcon restoration after stopping is also unconfirmed.
- **NVIDIA profile is untested.** `compose.nvidia.yaml`, NVDEC decoder selection and `kmssink` on nvidia-drm have never run; the NVIDIA device nodes in a container are only described, not tested.
- **Non-root player on the i9 host.** The container runs as uid 1000 with the device groups added by `group_add`. On the Thor sibling (nvidia-drm, same base image) `kmssink` got DRM master as uid 1000 and ALSA HDMI played through the audio gid; the DRM core's first-opener rule is the same on i915, but that is unconfirmed here. Not checked without the i9: that `VIDEO_GID`/`RENDER_GID`/`AUDIO_GID` as set by `pct set ...,gid=` give read/write on `card`, `renderD` and `/dev/snd/*` to that user, and ALSA playback as non-root. A wrong gid, once masked by root, now fails: compare the gids `make check-gpu` and `make check-audio` show with `player.env`; a mismatch shows as "Permission denied" or as a libav decoder instead of VA-API.
- **Display ownership.** A display manager on the host (`gdm`) or another container holding the same card keeps DRM master, so `kmssink` cannot start. The player only logs the error and retries every `RETRY_SECONDS`.
- **Display rebuild after an error is untested on hardware.** A recoverable display error should rebuild the display pipeline after `RETRY_SECONDS`.
- **Decoder choice is by rank only.** `uridecodebin` may pick libav even when VA-API works, or fail to download VA frames efficiently. Check which decoder runs on the target (GST_DEBUG=3 or the page's pipeline messages) and pin it with `GST_PLUGIN_FEATURE_RANK` if needed. Only the convert and scale after the decoder is chosen explicitly (see the next point).
- **`vapostproc` convert and scale is unverified on hardware.** The video branch uses `videoconvert ! vapostproc add-borders=true ! video/x-raw,format=BGRx,width=W,height=H,pixel-aspect-ratio=1/1` when a startup test clip through it reaches EOS (`PLAYER_VA_POSTPROC=0` forces the CPU chain); only the software chain has run, and the image has no render device. To check on the i9: the startup log says `vapostproc`; iHD offers BGRx output to system memory (otherwise negotiation fails and the picture stays black); a 4:3 and a vertical clip keep their aspect ratio with black borders and square pixels (`add-borders` honouring the fixed PAR); VA frames from `vah264dec` and system-memory frames from libav both link; RSS and cgroup memory at 4K output stay under 384 MB (i915 GEM memory is charged to the cgroup); a mid-stream resolution change re-fits; and CPU use at 4K output drops from the software figure (about 55-60% of one core for the 1080p to 4K convert and scale, plus about 20% for the display side, measured on 1 core).

## Audio (needs hardware)

- **`aplay`/`amixer` inside Docker with only `/dev/snd` passed.** Docker masks `/proc/asound`; the listing is expected to work from the device nodes alone.
- **`hw:` at S16LE/48 kHz.** HDMI codecs may refuse it, in which case the device needs `plughw:`.
- **HDMI PCM to port mapping and jack controls.** Which `DEV=` is which connector, and whether `HDMI/DP,pcm=N Jack` is reported, differs per driver; `connected` is only a hint for `auto`.
- **A/V offset.** `PLAYER_AV_OFFSET_MS` has not been measured; lip sync with the real sink latency is unconfirmed.
- **Multi-hour drift.** The pipelines share the system clock and `alsasink` absorbs the card's drift; unconfirmed over hours.
- **`interaudiosink async=false` with HTTP preroll.** Video and audio branches are meant to preroll independently; unconfirmed on real network streams.
- **Video-only MP4 EOS and loop.** Verified on generated files in the container, not on real recordings.
- **`pct set` device passthrough with the audio gid in an unprivileged LXC.** The README entries are unconfirmed.

## Security

- **No TLS.** The server speaks plain HTTP and the page sends the bearer token about 3 times a second. `PLAYER_BIND` limits the interfaces it listens on (default `0.0.0.0` with host networking), but the token still travels in clear on the ones it does. Put TLS or a reverse proxy in front.

## Robustness

- **A large rejected upload may still reach the browser as a network error.** After a 400 or 413 the server reads and discards the rest for at most 3 s or 8 MiB (`player/linger.py`), which covers small and medium uploads. A larger one, such as a 100 MB file of the wrong type, is still sending when the socket closes, so the kernel resets it; browsers that read the response only after sending the whole body (Firefox) then show a network failure. A raw-socket client that sends first and reads after got its 400 or 413 up to about 10 MiB (the 8 MiB linger plus socket buffers; measured over the LAN on the Thor sibling) and a send error above that, though the reply could still be read. Untested from a real browser.
- **A GStreamer crash takes down the whole server.** Pipelines run in-process, so a segfault in a decoder kills the service; compose's `restart: unless-stopped` brings it back in a few seconds.
- **A source slow to release its sinks can still silence the next one.** A replaced source is torn down on a helper thread (`player/teardown.py`); the worker waits at most 1 s for its `interaudiosink` to reach NULL, because on GStreamer 1.24 that transition silences every other `interaudiosink` on the channel. Past that the new source starts anyway and the status log says so; its audio may stay silent until the next switch.

## Playback

- **No AC3/DTS passthrough and no volume control.** Audio is decoded and played as 48 kHz stereo PCM at full level.
- **25 fps streams repeat about one frame in six.** The display pipeline runs at a fixed 30 fps. Matching the stream's rate needs a decision on how to handle different rates.
- **A resolution the monitor does not support is not detected.** `PLAYER_WIDTH`/`PLAYER_HEIGHT` are passed to the caps as given.
- **YouTube is capped at 1080p and may still get AV1.** H.264 (`vcodec^=avc1`) is tried first; a video without an H.264 track up to 1080p falls back to any MP4 video, which can be AV1. Whether that decodes in hardware on the i9 iGPU, and the CPU cost of 1080p scaled to a 4K output, are unverified.

## Deployment

- **The player host needs git pull access to the repo.** `make update` runs `git pull --ff-only` and `make deploy` runs it over ssh, so both fail on a host with no credentials for the repository. Add a read-only deploy key on the host, or use agent forwarding (`ssh -A`).
- **yt-dlp goes stale.** It is pinned in the `Dockerfile` with its checksum; YouTube changes break older releases, so lookups fail until the pin is bumped. Recent yt-dlp releases may also want a JavaScript runtime for some YouTube formats; none is installed.
