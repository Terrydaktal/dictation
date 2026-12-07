# Dictation Paste Trace

A KWin effect for transfer-aware clipboard restoration, with optional
diagnostic logging and an isolated X11 RECORD observer. The dictation helper
adds a paste ID to the existing transient CopyQ offer. KWin watches the
focused native Wayland recipient's text pipe only after dispatching Ctrl+V to
that client. It acknowledges a transfer when bytes were written and the last
writer closed the pipe, without reading clipboard contents or logging keys.
The helper leaves a 30 ms grace period, then restores only if the temporary
offer is still current. It never retries a paste.

XWayland, untagged offers and absent acknowledgements retain the old 500 ms
timeout. Set `ASSISTANT_PASTE_EARLY_RESTORE=0` to always use the fixed timeout.

## Enable and Watch

Build against the running KDE installation (KWin 6.8 headers, Qt 6, ECM,
KF6 CoreAddons, Wayland server, X11, Xtst and XCB RES):

```sh
cmake -S paste-trace -B "${XDG_CACHE_HOME:-$HOME/.cache}/dictation-paste-trace" \
  -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=Release
cmake --build "${XDG_CACHE_HOME:-$HOME/.cache}/dictation-paste-trace"
sudo cmake --install "${XDG_CACHE_HOME:-$HOME/.cache}/dictation-paste-trace"
qdbus6 org.kde.KWin /Effects org.kde.kwin.Effects.loadEffect dictation-paste-trace
kwriteconfig6 --file kwinrc --group Plugins --key dictation-paste-traceEnabled true
mkdir -p "$XDG_RUNTIME_DIR/assistant-desktop-dictation"
touch "$XDG_RUNTIME_DIR/assistant-desktop-dictation/paste-trace.enabled"
```

The loader should print `true`. While the effect is loaded it automatically
advertises receipt support. The separate `paste-trace.enabled` marker enables
the five-second diagnostic window per tagged offer. Neither requires a
Whisper or desktop queue restart. Observe the logs:

```sh
tail -F "${XDG_STATE_HOME:-$HOME/.local/state}/assistant-desktop-dictation/dictation.log"
journalctl --user -f -u plasma-kwin_wayland.service --grep 'dictation-paste-trace'
```

## Interpret a Miss

- Match `paste_id` in both logs. The helper logs the focused class, shortcut
  system time and restore call start/end; KWin logs the **actual selection
  change**. A replacement may be the restored clipboard or a different copy.
- `clipboard_restore_trigger=transfer-complete` means the fixed wait was
  skipped. The `clipboard_transfer_closed` event means the pipe was written
  to and closed, not that the text has rendered on screen.
- `transport=wayland offer=dictation` is a text request for the tagged
  offer, with the requesting PID. `offer=replacement` is a request for the
  subsequent untagged offer. Compare the times with the shortcut and restore.
- `transport=wayland-data-control` is not evidence that the focused editor
  pasted. It includes clipboard-manager reads and the helper's own verification.
- `transport=xwayland` records the actual X11 client's text conversion
  request, including its XIDs, PID when available, and the Wayland clipboard
  state when KWin observed the log. That state is not proof of which bytes
  the X11 bridge served. Some clients cache clipboard text and may not issue a
  new request at Ctrl+V. No event proves that the editor inserted or displayed text.
- `clipboard_offer_tagged=0` means the helper fell back to `wl-copy`.
  That path does not support attaching the extra MIME marker, so there is only
  helper-side timing for that paste. Direct typing does not use the clipboard.

To stop diagnostic logging, remove the runtime marker. To also disable
transfer-aware restoration, unload the effect and disable autoload:

```sh
rm -f "$XDG_RUNTIME_DIR/assistant-desktop-dictation/paste-trace.enabled"
qdbus6 org.kde.KWin /Effects org.kde.kwin.Effects.unloadEffect dictation-paste-trace
kwriteconfig6 --file kwinrc --group Plugins --key dictation-paste-traceEnabled false
```

If an update was hot-loaded as `dictation-paste-trace-live` to avoid KWin's
plugin cache, use that name in the unload command for the current session.
