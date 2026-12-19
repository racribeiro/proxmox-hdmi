# Open points

Known issues and follow-ups, most important first within each group. Remove an entry when it is fixed.

## Not yet verified

- **Not tested on real Proxmox hardware.** Only the unit tests and the pipelines with `fakesink` in place of `kmssink` have run (on a VM without a GPU). VA-API decode, `kmssink` on i915, taking the display from fbcon and returning it are all unconfirmed.
- **Proxmox container steps are unconfirmed.** The `pct set` device entries, group ids and `nesting=1` in the README come from other containers on the host, not from running this player.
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

- **Token sent unencrypted on every interface.** The server listens on `0.0.0.0:8092` over plain HTTP with host networking, and the page sends the bearer token about 3 times a second. Make the bind address configurable, put TLS or a reverse proxy in front, or at least state this in the README.
- **Container runs as root.** Add a non-root user in the `video` and `render` groups and give it ownership of `./data`.
- **Uploads are checked by extension only.** Any bytes are stored and later handed to `decodebin`. Check the PNG/JPEG signature before saving.
- **Upload name check has no test.** The token check and request-length handling are covered by the saved-streams tests, but nothing exercises the image upload route.

## Robustness

- **A GStreamer crash takes down the whole server.** Pipelines run in-process, so a segfault in a decoder kills the service; compose's `restart: unless-stopped` brings it back in a few seconds.
- **A stream that hangs on teardown blocks switches.** `_stop` calls `set_state(NULL)` on the single worker thread with no timeout (`player/engine.py`); later switches are saved but not applied until it returns. Move the source teardown to a helper thread if it shows up.

- **A slow ALSA enumeration delays source switches.** With `auto`, each audio (re)build runs `aplay` and `amixer` (2 s timeout each, per card) on the engine worker, so a slow or hung enumeration can delay a source switch by up to 2 s × (1 + cards). Fix: resolve the device outside the worker.

## Playback

- **No AC3/DTS passthrough and no volume control.** Audio is decoded and played as 48 kHz stereo PCM at full level.
- **`auto` audio is not re-resolved on hotplug.** The HDMI device is picked when the audio pipeline is built (start, device change, retry after an error); plugging a monitor later needs the choice made again or a restart.
- **25 fps streams repeat about one frame in six.** The display pipeline runs at a fixed 30 fps. Matching the stream's rate needs a decision on how to handle different rates.
- **Streams are stretched, not letterboxed, to the output size.** A stream whose aspect ratio differs from the monitor's is distorted; images are letterboxed.
- **A resolution the monitor does not support is not detected.** `PLAYER_WIDTH`/`PLAYER_HEIGHT` are passed to the caps as given.

## Deployment

- **The player host needs git pull access to the repo.** `make update` runs `git pull --ff-only` and `make deploy` runs it over ssh, so both fail on a host with no credentials for the repository. Add a read-only deploy key on the host, or use agent forwarding (`ssh -A`).
