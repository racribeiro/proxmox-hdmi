# Open points

Known issues and follow-ups, most important first within each group. Remove an entry when it is fixed.

## Not yet verified

- **Nothing has run on the Core i9 target yet.** The Haswell deployment (CT 112) confirmed KMS, VA-API, the screen and HDMI audio with the earlier in-pipeline audio. On the i9 host check: `vainfo` picks iHD without `LIBVA_DRIVER_NAME` and lists H.264/HEVC/AV1 decode (Ubuntu 24.04 ships intel-media-driver 24.1, which may predate Lunar/Arrow Lake support); the kernel driver is `i915` or `xe` (`PLAYER_KMS_DRIVER`); `kmssink` at 3840x2160 and the CPU cost of converting every frame at that size; that `auto` finds the HDMI PCM (card 1, device 3 on the first host) and that `hw:` accepts S16LE/48 kHz.
- **YouTube extractor coverage is limited.** A public Blender Foundation video was verified over the direct streaming path at up to 360p (the cap is now 1080p, not yet checked on hardware), with audio played inside the source pipeline; the current two-decoder pipeline feeding the shared audio output has only run on local files in the container. Private, age-restricted, live and member-only videos have not been checked. fbcon restoration after stopping is also unconfirmed.
- **NVIDIA profile is untested.** `compose.nvidia.yaml`, NVDEC decoder selection and `kmssink` on nvidia-drm have never run; the NVIDIA device nodes in a container are only described, not tested.
- **Display ownership.** A display manager on the host (`gdm`) or another container holding the same card keeps DRM master, so `kmssink` cannot start. The player only logs the error and retries every `RETRY_SECONDS`.
- **Display rebuild after an error is untested on hardware.** A recoverable display error should rebuild the display pipeline after `RETRY_SECONDS`.
- **Decoder choice is by rank only.** `uridecodebin` may pick libav even when VA-API works, or fail to download VA frames efficiently; `vapostproc` is not used. Check which decoder runs on the target (GST_DEBUG=3 or the page's pipeline messages) and pin it with `GST_PLUGIN_FEATURE_RANK` if needed.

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
- **Container runs as root.** Add a non-root user in the `video` and `render` groups and give it ownership of `./data`.

## Robustness

- **A rejected upload may reach the browser as a network error.** A 400 (wrong file signature) or 413 is sent before the body is read, and the connection closes with the rest of the upload unread, which can make the kernel reset it; over loopback curl still gets the response, but a browser on another machine may show a network failure instead of the message. Draining the body (bounded) or shutting down the write side and reading briefly before closing would avoid it. Untested off loopback.
- **A GStreamer crash takes down the whole server.** Pipelines run in-process, so a segfault in a decoder kills the service; compose's `restart: unless-stopped` brings it back in a few seconds.
- **A stream that hangs on teardown blocks switches.** `_stop` calls `set_state(NULL)` on the single worker thread with no timeout (`player/engine.py`); later switches are saved but not applied until it returns. Move the source teardown to a helper thread if it shows up.

## Playback

- **No AC3/DTS passthrough and no volume control.** Audio is decoded and played as 48 kHz stereo PCM at full level.
- **`auto` audio is not re-resolved on hotplug.** The HDMI device is picked when the audio pipeline is built (start, device change, retry after an error); plugging a monitor later needs the choice made again or a restart.
- **25 fps streams repeat about one frame in six.** The display pipeline runs at a fixed 30 fps. Matching the stream's rate needs a decision on how to handle different rates.
- **A resolution the monitor does not support is not detected.** `PLAYER_WIDTH`/`PLAYER_HEIGHT` are passed to the caps as given.
- **YouTube is capped at 1080p and may still get AV1.** H.264 (`vcodec^=avc1`) is tried first; a video without an H.264 track up to 1080p falls back to any MP4 video, which can be AV1. Whether that decodes in hardware on the i9 iGPU, and the CPU cost of 1080p scaled to a 4K output, are unverified.
- **A buffering pause longer than 1 s blanks the display.** The source pipeline is paused while an http(s) source refills (and YouTube's two tracks each refill), but `intervideosrc` in the display pipeline outputs black once it has had no frame for its `timeout` (1 s by default). Raising it in `display_description` would hold the last frame through the pause, and also for that long after a source stops or fails; not decided.
- **A buffering stall has no timeout.** An http(s) source that stops delivering below 100% stays paused for good: it never reports playing and is not retried, where before it sat in PLAYING with nothing to show. A timeout that turns a long stall into a source error would hand it to the retry and backoff.

## Deployment

- **The player host needs git pull access to the repo.** `make update` runs `git pull --ff-only` and `make deploy` runs it over ssh, so both fail on a host with no credentials for the repository. Add a read-only deploy key on the host, or use agent forwarding (`ssh -A`).
- **yt-dlp goes stale.** It is pinned in the `Dockerfile` with its checksum; YouTube changes break older releases, so lookups fail until the pin is bumped. Recent yt-dlp releases may also want a JavaScript runtime for some YouTube formats; none is installed.
