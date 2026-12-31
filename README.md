# Dictation (`~/Dev/dictation`)

Wayland/KDE desktop voice dictation unifying both hotkey pipelines and a shared instant-paste helper:

- **Cancel (numpad `*` or `/`):** xremap runs `rambler/toggle.sh --cancel`. The latest 20 nonempty cancelled Whisper and live Rambler recordings are kept together in `~/.local/state/assistant-desktop-dictation/cancelled/`, separate from completed history. Cancelled recordings are not pasted or automatically retried. Cancelling while idle leaves completed jobs alone. Audio already streamed to Rambler cannot be recalled.
- **Retry last cancellation (Ctrl+numpad `/`):** focus the destination, press the shortcut and release Ctrl. `whisper/transcribe-and-type.py --retry-cancelled` sends the newest cancelled Whisper or Rambler WAV to the transcription server once and pastes the result. It leaves the original in cancelled history. An active recording or another retry makes this a no-op. Missing audio and failed requests display a notification; no retry is queued.
- **Whisper (`Num++`):** records 16 kHz mono WAV via PipeWire (with automatic direct-ALSA fallback), queues completed recordings in `~/.local/state/assistant-desktop-dictation/queue/`, uploads to `http://127.0.0.1:5001/transcribe_raw` ([`transcription-server`](https://github.com/Terrydaktal/transcription-server)), and inserts the transcript.
- **Rambler (`Num+-`):** persistent live-streaming daemon (`stream-daemon.py`) that captures 16 kHz PCM from PipeWire/ALSA, encodes 100 ms Ogg/Opus pages with `ffmpeg`, and streams over HTTP/2 gRPC (`S3Bidi`) to Google’s `beyond-a2a-recognizer` (Gemini v3, profanity filter off, `en-GB` default), with 3–4 minute rolling segments, local Whisper fallback, and failed-WAV preservation under `~/.local/state/rambler-desktop-dictation/failed/`.
- **Choose Rambler on Stop:** press `Num++` to start recording, then `Num+-` to stop and send the whole clip to Rambler instead of Whisper. The handoff moves the WAV to `~/.local/state/rambler-desktop-dictation/pending/` before releasing it for transcription. If Rambler fails, the WAV is kept in `failed/` without falling back to Whisper. `Num+-` still toggles live Rambler when there is no active Whisper recording.
- **Choose Whisper on Stop:** press `Num+-` to start Rambler, then `Num++` to stop and queue the entire local WAV for Whisper, even if the server is offline. Only Whisper's result is pasted. Audio already streamed to Rambler cannot be recalled.
- **Shared text insertion (`wayland-type-helper.sh`):** instant tagged-clipboard paste via CopyQ (`application/x-assistant-dictation-transient`, ignored by CopyQ history) with automatic clipboard restore, `Ctrl+V` / `Ctrl+Shift+V` terminal routing, `wl-copy`/`wl-paste` fallback, and paced `ydotool type` fallback.

---

## Project Structure

```text
dictation/
├── pyproject.toml                       # uv environment (httpx[http2])
├── wayland-type-helper.sh               # Shared instant paste + paced ydotool fallback helper
├── whisper/
│   ├── toggle.sh                        # Num++ start/stop toggle, PipeWire health check & ALSA fallback
│   ├── queue-worker.sh                  # Starts or wakes the single persistent queue consumer
│   ├── stop-recorder.py                 # Signals the recorder and waits for exit with a Linux pidfd
│   ├── transcribe-and-type.py           # Consumes the queue, uploads WAVs, inserts text, reports delivery
│   └── net.local.dictation-whisper.desktop # KDE launcher for Num++
├── rambler/
│   ├── toggle.sh                        # Num+- socat toggle (auto-starts stream-daemon.py)
│   ├── stream-daemon.py                 # Combined live-streaming Rambler daemon (~37 MB RAM, ~2 ms toggle)
│   ├── s3.py                            # S3Bidi Gemini v3 protobuf + HTTP/2 client
│   ├── rambler.env.example              # Local credential template (~/.config/dictation/rambler.env)
│   └── net.local.dictation-rambler.desktop # KDE launcher for Num+-
├── docs/
│   └── desktop-recording-startup.md     # PipeWire vs ALSA microphone startup latency audit
└── tests/
    ├── test_desktop_dictation.py
    ├── test_desktop_recording_queue.py
    ├── test_rambler_stream_daemon.py
    └── test_wayland_type_helper.py
```

---

## How Both Pipelines Work

### Whisper (`Num++`) vs Rambler (`Num+-`) Background Processes
1. **Where the model runs:**
   - **Whisper (`Num++`)** runs locally on your GPU via [`~/Dev/transcription-server/whisper_service.py`](https://github.com/Terrydaktal/transcription-server) (`127.0.0.1:5001`, keeping the model warm in VRAM), paired with a lightweight FIFO queue consumer (`whisper/queue-worker.sh`) that sends finished WAVs and inserts the returned text.
   - **Rambler (`Num+-`)** runs remotely on Google’s S3 endpoint (`speechs3proto2-pa.googleapis.com`), so no local model server is needed — only `rambler/stream-daemon.py` runs on your machine.
2. **Combined Rambler daemon (`rambler/stream-daemon.py`):**
   - Handles recording control, live Ogg/Opus streaming, and text insertion inside one lightweight Python process (~37 MB RAM) listening on `$XDG_RUNTIME_DIR/rambler-desktop-dictation/control.sock` so `rambler/toggle.sh` starts/stops a stream in ~2 ms without paying Python startup cost on every keypress.

### Recording, PipeWire Latency & Direct-ALSA Fallback
- First press starts a uniquely named 16 kHz mono PCM16 WAV capture; second press stops and queues it. Recording controls remain completely independent of network uploads and retries.
- Desktop Whisper prepends 300 ms of digital silence (4,800 samples) in memory before uploading. The queue, history and Rambler handoff keep the original WAV. This adds no recording delay and cannot recover speech before the microphone starts. The server's speech detector can trim excess leading silence.
- A silent `Recording ready` indicator appears when samples reach the WAV. KDE uses Plasma's on-screen display; other desktops or missing OSD services use a notification. The background cue logs `first_audio_observed_ms` from recorder startup to the first poll that sees samples, including polling delay, not the exact microphone latency. Disable the cue and its log with `ASSISTANT_RECORDING_READY_CUE=0`. There is no recording before the first press.
- Stop retains 220 ms of real microphone audio after the press before finalizing an active WAV. Use `ASSISTANT_RECORDING_TAIL_MS=0` for immediate Stop, or set another value up to 1000 ms. An input that hasn't written samples yet can still be stopped immediately.
- PipeWire is invoked with `--latency 10ms` to reduce capture buffering without keeping the mic open between recordings or pinning the global graph quantum. The [microphone startup audit](docs/desktop-recording-startup.md) measured a median of **22 ms** from toggle launch to first WAV samples (vs **31 ms** with automatic buffering).
  - Override with `ASSISTANT_PIPEWIRE_LATENCY_MS` (`1`–`1000`, or `0` for automatic buffering).
- A background health check starts after **750 ms** (`ASSISTANT_PIPEWIRE_HEALTH_DELAY_S`) and gives a live PipeWire process up to **3 seconds** (`ASSISTANT_PIPEWIRE_STARTUP_TIMEOUT_MS`), polled every 100 ms, to produce audio beyond the 44-byte WAV header without delaying Stop.
- If PipeWire exits or misses the startup deadline, capture falls back automatically to direct ALSA (`plughw`), preferring `Yeti Stereo Microphone` or otherwise the first capture device (`ASSISTANT_ALSA_DEVICE=plughw:<card>,<device>` overrides detection). Any audio arriving before fallback or flushed on shutdown is preserved, never overwritten.

### Durable Offline Queue & Delivery Reporting (Whisper `Num++`)
- Finalized Whisper recordings wait under `$XDG_STATE_HOME/assistant-desktop-dictation/queue/` and survive server restarts or crashes. Pending audio has no automatic count or byte eviction. A low-space warning appears below 500 MiB free; recording still requires available storage.
- The recorder and queue worker enforce owner-only access to the queue (`0700`). New WAV recordings and JSON metadata are private from creation (`0600`).
- `whisper/queue-worker.sh` starts one Python consumer that waits on `$XDG_RUNTIME_DIR/assistant-desktop-dictation/worker-wakeup.fifo` without starting Python per recording. Unavailable-server errors retry with exponential backoff (`ASSISTANT_QUEUE_RETRY_INITIAL_S`, default `1`; `ASSISTANT_QUEUE_RETRY_MAX_S`, default `30`).
- Starting `whisper_service.py` (or invoking `whisper/queue-worker.sh`) immediately wakes the existing worker rather than waiting for the backoff timer or spawning a second consumer.
- Logs are written to `$XDG_STATE_HOME/assistant-desktop-dictation/dictation.log`; control locks live under `$XDG_RUNTIME_DIR/assistant-desktop-dictation/`.
- Whisper and Rambler move completed WAVs into one local history at `$XDG_STATE_HOME/assistant-desktop-dictation/history/` (the last 20 across both backends). This includes real audio for which transcription returned no speech, but not empty captures. The file suffix identifies which recorder handled the clip.
- Alongside `history/`, the same directory has `failed/` (including refused pastes), `cancelled/` and `recovered/` (interrupted captures). Each holds the latest 20 separately, shared across Whisper and Rambler. These files are for manual review and are never automatically submitted. Older diagnostics in legacy directories are not migrated or removed.
- Each new archived WAV has a private JSON file with the same stem. It records timing, outcome and, when available, the original and final transcripts, model, decoding settings, delivery status and destination application. The JSON expires with the audio. The queue worker and Rambler daemon recover unfinished WAVs and repair known PCM headers when possible.
- Clipboard paste reports time until the shortcut was sent separately from the wait and restore attempt. The shortcut timestamp does not guarantee the application has displayed the text.
- With the KWin effect loaded, a native Wayland paste restores the clipboard shortly after the destination's text transfer closes. Otherwise it retains the fixed timeout and never overwrites a newer manual copy.
- For intermittent misses on KDE Wayland, see [the scoped paste trace](paste-trace/README.md). It correlates the shortcut with real clipboard selection changes and text requests without recording clipboard contents.
- `whisper/transcribe-and-type.py` reports delivery timing and modifier refusals to `/desktop-delivery-report`; refused text is never retried as delayed keyboard input.

### Shared Text Insertion (`wayland-type-helper.sh`)
- When CopyQ advertises `application/x-copyq-owner`, the helper waits for `cmd/provideClipboard` before checking the text. The initial CopyQ server offer can already contain the correct text but be withdrawn while the destination is reading it.
- **Default (`ASSISTANT_INSERT_MODE=paste`):** publishes UTF-8 text via CopyQ tagged with `application/x-assistant-dictation-transient` (ignored by CopyQ’s history override), polls `wl-paste` + `sha256sum` to verify the transient offer is live with matching bytes and no stale `image/*` format before sending `Ctrl+V` (GUI apps and `xfce4-terminal`) or `Ctrl+Shift+V` (other terminal emulators), waits `0.5s` (`ASSISTANT_PASTE_RESTORE_DELAY_S`), and restores the prior CopyQ item only if the transient offer is still active. Retries transient publish once if CopyQ raced on handoff, and falls back to `wl-copy`/`wl-paste` (when no image is on the clipboard) or `ydotool type` instead of pasting an unverified clipboard.
- **Paced typing fallback (`ASSISTANT_INSERT_MODE=type`):** uses a paced 3-character lead-in (10 ms key holds, 20 ms between characters, 30 ms settling pause; ~100 ms per message) before the fast remainder to avoid dropped opening characters in web editors.
- Both modes verify no modifier keys are held before insertion (and monitor for modifiers pressed during typing). The destination editor must already be focused; the helper never steals focus or inserts sacrificial characters.

---

## Setup & Execution Order

1. Install Python dependencies with `uv`:
   ```sh
   cd ~/Dev/dictation
   UV_CACHE_DIR=/data/.cache/uv uv sync
   ```
2. Configure local Rambler credentials (kept outside git):
   ```sh
   mkdir -p ~/.config/dictation
   cp rambler/rambler.env.example ~/.config/dictation/rambler.env
   chmod 600 ~/.config/dictation/rambler.env
   # Edit ~/.config/dictation/rambler.env to fill RAMBLER_S3_API_KEY and RAMBLER_S3_ANDROID_CERT
   ```
3. Install KDE launchers into `~/.local/share/applications/` and rebuild KDE’s service cache:
   ```sh
   cp whisper/net.local.dictation-whisper.desktop ~/.local/share/applications/
   cp rambler/net.local.dictation-rambler.desktop ~/.local/share/applications/
   kbuildsycoca6 --noincremental
   ```
4. Bind `Desktop Dictation Toggle` to `Num++` and `Rambler Dictation Toggle` to `Num+-` in KDE Shortcuts.
   For local Whisper, follow the transcription server's desktop authentication setup. `whisper_auth.py` reads the owner-only file `~/.config/transcription-server/whisper.key` for uploads, delivery reports and Rambler's local Whisper fallback. It sends the credential only to HTTP loopback addresses on port 5001. Keep the file outside the repository. Dictation logs record timing and status without the transcript.
5. For Whisper (`Num++`), start `whisper_service.py` from `~/Dev/transcription-server` (`127.0.0.1:5001`) — or record offline and let the queue drain automatically when the server starts. For Rambler (`Num+-`), pressing `Num+-` auto-starts `rambler/stream-daemon.py`.

---

## Running Tests & Shell Validation

```sh
cd ~/Dev/dictation
python3 -m unittest discover -s tests -v
shellcheck wayland-type-helper.sh whisper/toggle.sh whisper/queue-worker.sh rambler/toggle.sh
```
