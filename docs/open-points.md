# Open points

Known issues and follow-ups, most important first within each group. Remove an entry when it is fixed.

## Not yet verified

- **Not tested on real Proxmox hardware.** Only the unit tests and the pipelines with `fakesink` in place of `kmssink` have run (on a VM without a GPU). VA-API decode, `kmssink` on i915, taking the display from fbcon and returning it are all unconfirmed.
- **Proxmox container steps are unconfirmed.** The `pct set` device entries, group ids and `nesting=1` in the README come from other containers on the host, not from running this player.
- **NVIDIA profile is untested.** `compose.nvidia.yaml`, NVDEC decoder selection and `kmssink` on nvidia-drm have never run; the NVIDIA device nodes in a container are only described, not tested.
- **Display ownership.** A display manager on the host (`gdm`) or another container holding the same card keeps DRM master, so `kmssink` cannot start. The player only logs the error and retries every `RETRY_SECONDS`.
- **Display rebuild after an error is untested on hardware.** A recoverable display error should rebuild the display pipeline after `RETRY_SECONDS`.
- **Decoder choice is by rank only.** `uridecodebin` may pick libav even when VA-API works, or fail to download VA frames efficiently; `vapostproc` is not used. Check which decoder runs on the target (GST_DEBUG=3 or the page's pipeline messages) and pin it with `GST_PLUGIN_FEATURE_RANK` if needed.

## Security

- **Upload size limit can be bypassed.** `Content-Length: -1` passes the size check and `rfile.read(-1)` reads until the client disconnects, so anyone with the token can fill memory; a cut-off upload is also saved as if complete (`player/server.py`, `_body` and the PUT route). Reject a missing, negative or non-numeric length with 400/411, and require `len(data) == length`.
- **Token sent unencrypted on every interface.** The server listens on `0.0.0.0:8092` over plain HTTP with host networking, and the page sends the bearer token about 3 times a second. Make the bind address configurable, put TLS or a reverse proxy in front, or at least state this in the README.
- **Container runs as root.** Add a non-root user in the `video` and `render` groups and give it ownership of `./data`.
- **Uploads are checked by extension only.** Any bytes are stored and later handed to `decodebin`. Check the PNG/JPEG signature before saving.
- **Security paths have no tests.** Nothing covers the token check (missing, wrong, right), the upload name check or the request-length handling.

## Robustness

- **A GStreamer crash takes down the whole server.** Pipelines run in-process, so a segfault in a decoder kills the service; compose's `restart: unless-stopped` brings it back in a few seconds.
- **A stream that hangs on teardown blocks switches.** `_stop` calls `set_state(NULL)` on the single worker thread with no timeout (`player/engine.py`); later switches are saved but not applied until it returns. Move the source teardown to a helper thread if it shows up.
- **JSON that is not an object drops the request.** A body like `[]` or `"x"` raises `AttributeError` in `validate`. Raise `ValueError` when the body is not a dict.
- **Leftover `.part` files show up in the image list.** A crashed upload leaves `.<name>.part`, and the list includes every file. Filter the names through `NAME_RE`.

## Playback

- **"Delayed linking failed" in the page's messages for streams without audio.** It comes from the `d. ! audioconvert` branch in `player/pipelines.py` and is harmless, but it looks like an error.
- **25 fps streams repeat about one frame in six.** The display pipeline runs at a fixed 30 fps. Matching the stream's rate needs a decision on how to handle different rates.
- **Streams are stretched, not letterboxed, to the output size.** A stream whose aspect ratio differs from the monitor's is distorted; images are letterboxed.
- **A resolution the monitor does not support is not detected.** `PLAYER_WIDTH`/`PLAYER_HEIGHT` are passed to the caps as given.
