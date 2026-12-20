# Open points

Known issues and follow-ups, most important first within each group. Remove an entry when it is fixed.

## Not yet verified

- **YouTube extractor coverage is limited.** A public Blender Foundation video was verified over the direct streaming path at up to 360p. Private, age-restricted, live and member-only videos have not been checked. fbcon restoration after stopping is also unconfirmed.
- **NVIDIA profile is untested.** `compose.nvidia.yaml`, NVDEC decoder selection and `kmssink` on nvidia-drm have never run; the NVIDIA device nodes in a container are only described, not tested.
- **Display ownership.** A display manager on the host (`gdm`) or another container holding the same card keeps DRM master, so `kmssink` cannot start. The player only logs the error and retries every `RETRY_SECONDS`.
- **Display rebuild after an error is untested on hardware.** A recoverable display error should rebuild the display pipeline after `RETRY_SECONDS`.
- **Decoder choice is by rank only.** `uridecodebin` may pick libav even when VA-API works, or fail to download VA frames efficiently; `vapostproc` is not used. Check which decoder runs on the target (GST_DEBUG=3 or the page's pipeline messages) and pin it with `GST_PLUGIN_FEATURE_RANK` if needed.

## Security

- **Token sent unencrypted on every interface.** The server listens on `0.0.0.0:8092` over plain HTTP with host networking, and the page sends the bearer token about 3 times a second. Make the bind address configurable, put TLS or a reverse proxy in front, or at least state this in the README.
- **Container runs as root.** Add a non-root user in the `video` and `render` groups and give it ownership of `./data`.
- **Uploads are checked by extension only.** Any bytes are stored and later handed to `decodebin`. Check the PNG/JPEG signature before saving.
- **Upload name check has no test.** The token check and request-length handling are covered by the saved-streams tests, but nothing exercises the image upload route.

## Robustness

- **A GStreamer crash takes down the whole server.** Pipelines run in-process, so a segfault in a decoder kills the service; compose's `restart: unless-stopped` brings it back in a few seconds.
- **A stream that hangs on teardown blocks switches.** `_stop` calls `set_state(NULL)` on the single worker thread with no timeout (`player/engine.py`); later switches are saved but not applied until it returns. Move the source teardown to a helper thread if it shows up.
- **JSON that is not an object drops the request.** A body like `[]` or `"x"` raises `AttributeError` in `validate`. Raise `ValueError` when the body is not a dict.
- **Leftover `.part` files show up in the image list.** A crashed upload leaves `.<name>.part`, and the list includes every file. Filter the names through `NAME_RE`.

## Playback

- **"Delayed linking failed" can appear for network streams without audio.** The stream pipeline has an optional audio branch; YouTube uses separate video and audio tracks.
- **25 fps streams repeat about one frame in six.** The display pipeline runs at a fixed 30 fps. Matching the stream's rate needs a decision on how to handle different rates.
- **Streams and uploaded MP4s are stretched to the output size.** A source whose aspect ratio differs from the monitor's is distorted; images are letterboxed.
- **Active resolution may not be exposed inside an LXC.** The player reads the active DRM connector mode when available; `PLAYER_WIDTH`/`PLAYER_HEIGHT` remain the fallback when the host does not expose that sysfs attribute to the container.
