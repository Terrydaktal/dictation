#!/usr/bin/env python3
from enum import IntEnum
import fcntl
import io
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from recording_history import (  # noqa: E402
    WAV_HEADER_BYTES, archive_recording, desktop_state_root, recover_interrupted, save_metadata, warn_low_space,
)
from whisper_auth import open_whisper  # noqa: E402


WHISPER_SERVER_URL = os.environ.get(
    "WHISPER_SERVER_URL", "http://127.0.0.1:5001/transcribe_raw"
)
DELIVERY_REPORT_URL = os.environ.get(
    "WHISPER_DELIVERY_REPORT_URL",
    os.environ.get(
        "WHISPER_CLIENT_EVENT_URL",
        WHISPER_SERVER_URL.rsplit("/", 1)[0] + "/desktop-delivery-report",
    ),
)
TYPE_HELPER = Path(__file__).resolve().parent.parent / "wayland-type-helper.sh"
LEADING_SILENCE_MS = 300


def log(message: str, *, error: bool = False) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {message}", file=sys.stderr if error else sys.stdout, flush=True)


def report_delivery(status: str, details: str) -> None:
    body = json.dumps({"status": status, "details": details}).encode()
    request = urllib.request.Request(
        DELIVERY_REPORT_URL,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with open_whisper(request, timeout=5):
            pass
    except Exception as exc:
        log(f"Could not report desktop delivery status {status!r}: {exc}", error=True)


def read_recording_metadata(audio_path: Path) -> dict:
    metadata_path = audio_path.with_suffix(".json")
    try:
        with metadata_path.open(encoding="utf-8") as metadata_file:
            payload = json.load(metadata_file)
        return payload if isinstance(payload, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        log(f"Could not read recording metadata {metadata_path}: {exc}", error=True)
        return {}


def metadata_integer(metadata: dict, key: str) -> int:
    try:
        value = int(metadata.get(key, -1))
    except (TypeError, ValueError):
        return -1
    return value if value >= 0 else -1


def recording_for_upload(audio_path: Path) -> bytes:
    """Pad the upload only. The queue and history always keep the original WAV."""
    try:
        with wave.open(str(audio_path), "rb") as src:
            params = src.getparams()
            if (params.nchannels, params.sampwidth, params.framerate) != (1, 2, 16000) or not params.nframes:
                return audio_path.read_bytes()
            output = io.BytesIO()
            with wave.open(output, "wb") as dst:
                dst.setparams(params)
                dst.writeframesraw(bytes(params.framerate * LEADING_SILENCE_MS // 1000 * params.sampwidth))
                while frames := src.readframes(65536):
                    dst.writeframesraw(frames)
            return output.getvalue()
    except (wave.Error, EOFError):
        # Older or interrupted captures may still be decodable by the server.
        return audio_path.read_bytes()


def transcribe(audio_path: Path, *, details=None) -> tuple[str, dict[str, int], int]:
    metadata = read_recording_metadata(audio_path)
    worker_started_ms = round(time.time() * 1000)
    stop_requested_ms = metadata_integer(metadata, "stop_requested_at_ms")
    recording_ready_ms = metadata_integer(metadata, "recording_ready_at_ms")
    queue_wait_ms = (
        max(0, worker_started_ms - recording_ready_ms)
        if recording_ready_ms >= 0
        else -1
    )
    file_read_started = time.monotonic()
    audio_data = recording_for_upload(audio_path)
    file_read_ms = round((time.monotonic() - file_read_started) * 1000)
    upload_started_ms = round(time.time() * 1000)
    stop_to_upload_ms = (
        max(0, upload_started_ms - stop_requested_ms)
        if stop_requested_ms >= 0
        else -1
    )
    request = urllib.request.Request(
        WHISPER_SERVER_URL,
        data=audio_data,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Client-Delivery-Report": "desktop",
            "X-Client-Recording-Duration-Ms": str(
                metadata_integer(metadata, "recording_duration_ms")
            ),
            "X-Client-Stop-Finalize-Ms": str(
                metadata_integer(metadata, "stop_finalize_ms")
            ),
            "X-Client-Queue-Wait-Ms": str(queue_wait_ms),
            "X-Client-File-Read-Ms": str(file_read_ms),
            "X-Client-Stop-To-Upload-Ms": str(stop_to_upload_ms),
        },
        method="POST",
    )
    started = time.monotonic()
    try:
        with open_whisper(request, timeout=120) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Whisper server returned HTTP {exc.code}") from exc
    elapsed_ms = round((time.monotonic() - started) * 1000)
    text = str(payload.get("text", "")).strip()
    if details is not None:
        details.update(metadata)
        details.update({key: payload.get(key) for key in ("backend", "model", "original_text", "decoding")})
        timings = payload.get("timings")
        details.update(text=text, transcription_ms=(
            timings.get("server_transcribe_ms", elapsed_ms) if isinstance(timings, dict) else elapsed_ms
        ))
    timings = {
        "client_recording_duration_ms": metadata_integer(
            metadata, "recording_duration_ms"
        ),
        "client_stop_finalize_ms": metadata_integer(metadata, "stop_finalize_ms"),
        "client_queue_wait_ms": queue_wait_ms,
        "client_file_read_ms": file_read_ms,
        "client_stop_to_upload_ms": stop_to_upload_ms,
        "whisper_round_trip_ms": elapsed_ms,
    }
    server_timings = payload.get("timings", {})
    if isinstance(server_timings, dict):
        timings.update(
            {
                key: int(value)
                for key, value in server_timings.items()
                if isinstance(value, (int, float))
            }
        )
    log(
        "Desktop transcription timing "
        f"client_recording_duration_ms={timings['client_recording_duration_ms']} "
        f"client_stop_finalize_ms={timings['client_stop_finalize_ms']} "
        f"client_queue_wait_ms={queue_wait_ms} "
        f"client_file_read_ms={file_read_ms} "
        f"client_stop_to_upload_ms={stop_to_upload_ms} "
        f"whisper_round_trip_ms={elapsed_ms}"
    )
    return text, timings, stop_requested_ms


def paste_phase_times(
    output: str, started_epoch: float, elapsed_ms: int
) -> tuple[int, int] | None:
    markers = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    try:
        shortcut = float(markers["paste_shortcut_sent"].replace(",", "."))
        restored = float(markers["clipboard_restore_finished"].replace(",", "."))
        if not started_epoch <= shortcut <= restored:
            return None
        shortcut_ms = round((shortcut - started_epoch) * 1000)
        restore_ms = round((restored - shortcut) * 1000)
    except (KeyError, ValueError, OverflowError):
        return None
    if shortcut_ms + restore_ms > elapsed_ms + 1:
        return None
    return shortcut_ms, restore_ms


def paste_target_details(output: str) -> str:
    markers = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    backend = markers.get("paste_clipboard_backend")
    shortcut = markers.get("paste_shortcut")
    if (
        "paste_shortcut_sent" not in markers
        or backend not in {"copyq", "wl"}
        or shortcut not in {"ctrl_v", "ctrl_shift_v"}
    ):
        return ""
    target = markers.get("paste_target_class", "")
    if not re.fullmatch(r"[-a-zA-Z0-9_.]{1,128}", target):
        target = "unknown"
    result = f"paste_target_class={target} paste_clipboard_backend={backend} paste_shortcut={shortcut}"
    restore_trigger = markers.get("clipboard_restore_trigger")
    if restore_trigger in {"transfer-complete", "timeout", "disabled"}:
        result += f" clipboard_restore_trigger={restore_trigger}"
    trace_id = markers.get("paste_trace_id", "")
    if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", trace_id):
        result += f" paste_id={trace_id} clipboard_offer_tagged={int(backend == 'copyq')}"
        for key in ("paste_shortcut_sent", "clipboard_restore_begin", "clipboard_restore_finished"):
            value = markers.get(key, "").replace(",", ".")
            if re.fullmatch(r"[0-9]{9,12}\.[0-9]{6}", value):
                result += f" {key}_epoch={value}"
    return result


def type_text(text: str) -> tuple[int, bool, str, tuple[int, int] | None, str]:
    started = time.monotonic()
    started_epoch = time.time()
    result = subprocess.run(
        [str(TYPE_HELPER)], input=text, text=True, capture_output=True, check=False,
        env={**os.environ, "ASSISTANT_PASTE_TIMING": "1"},
    )
    elapsed_ms = round((time.monotonic() - started) * 1000)
    if result.returncode == 0:
        return (
            elapsed_ms,
            True,
            "",
            paste_phase_times(result.stdout, started_epoch, elapsed_ms),
            paste_target_details(result.stdout),
        )

    details = (result.stderr or result.stdout).strip()
    if result.returncode == 5:
        log(f"{details} type_ms={elapsed_ms}", error=True)
        reason = (
            "modifier_pressed_during_typing"
            if "during typing" in details
            else "modifier_key_held_before_typing"
        )
        return elapsed_ms, False, reason, None, ""
    raise RuntimeError(details or f"Typing helper exited with status {result.returncode}")


def format_delivery_timing(
    timings: dict[str, int], stop_requested_ms: int, type_ms: int,
    paste_phases: tuple[int, int] | None = None,
) -> str:
    total_ms = (
        max(0, round(time.time() * 1000) - stop_requested_ms)
        if stop_requested_ms >= 0
        else -1
    )
    stop_to_upload_ms = timings.get("client_stop_to_upload_ms", -1)
    server_total_ms = timings.get("server_total_ms", -1)
    delivery_ms = type_ms
    delivery_fields = f"client_paste_ms={type_ms}"
    if paste_phases is not None:
        shortcut_ms, restore_ms = paste_phases
        delivery_ms = shortcut_ms + restore_ms
        delivery_fields = (
            f"client_paste_shortcut_sent_ms={shortcut_ms} + "
            f"client_clipboard_restore_ms={restore_ms}"
        )
    measured_values = (stop_to_upload_ms, server_total_ms, delivery_ms)
    if total_ms >= 0 and all(value >= 0 for value in measured_values):
        client_overhead_ms = total_ms - sum(measured_values)
        if client_overhead_ms >= 0:
            return (
                f"total_ms={total_ms} "
                f"(client_stop_to_upload_ms={stop_to_upload_ms} + "
                "client_network_and_delivery_overhead_ms="
                f"{client_overhead_ms} + server_total_ms={server_total_ms} + "
                f"{delivery_fields})"
            )
    return f"total_ms={total_ms} {delivery_fields.replace(' + ', ' ')}"


class RecordingOutcome(IntEnum):
    COMPLETE = 0
    RETRY = 1
    REFUSED = 3


def notify_retry(message: str) -> None:
    log(message)
    try:
        subprocess.run(["notify-send", "--app-name=Dictation", "Dictation", message], timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


def wait_for_shortcut_release() -> None:
    # A short take can finish while Ctrl is still down. Never bypass the paste guard.
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    state = Path(os.environ.get("WAYLAND_MODIFIER_STATE_FILE", runtime / "wayland_modifier_state.env"))
    deadline = time.monotonic() + 1.5
    try:
        while time.monotonic() < deadline and "CTRL=1" in state.read_text().splitlines():
            time.sleep(0.02)
    except OSError:
        pass


def retry_latest_cancelled() -> int:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    whisper = runtime / "assistant-desktop-dictation"
    rambler = runtime / "rambler-desktop-dictation"
    for directory in (whisper, rambler):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    with (whisper / "retry-cancelled.lock").open("a") as retry:
        try:
            fcntl.flock(retry, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Same acquisition order as Rambler handoff. Never wait for a stop
            # to finish and then unexpectedly submit the newly cancelled clip.
            with (rambler / "toggle.lock").open("a") as r, (whisper / "toggle.lock").open("a") as w:
                for lock in (r, w):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if (whisper / "current-audio-path").exists() or (whisper / "recorder.pid").exists():
                    return 0
                control = rambler / "control.sock"
                if control.exists():
                    with socket.socket(socket.AF_UNIX) as conn:
                        conn.settimeout(0.25)
                        conn.connect(str(control))
                        conn.sendall(b"status\n")
                        with conn.makefile("rb") as reply:
                            if reply.readline(32) != b"idle\n":
                                return 0
                cancelled = desktop_state_root() / "cancelled"
                audio = max(cancelled.glob("recording-*.wav"), default=None)
        except BlockingIOError:
            return 0
        except OSError as exc:
            log(f"Cannot determine recorder state: {exc}", error=True)
            notify_retry("Could not verify recorder status. Nothing sent.")
            return 1

        # Only the dedicated retry lock spans network and paste operations.
        if audio is None:
            notify_retry("No cancelled recordings to transcribe.")
            return 0
        outcome = process_recording(audio, manual_retry=True)
        if outcome == RecordingOutcome.RETRY:
            notify_retry("Retry failed. Check the transcription server. Recording kept.")
        elif outcome == RecordingOutcome.REFUSED:
            notify_retry("Transcription or paste refused. Recording kept.")
        return int(outcome)


def process_recording(audio_path: Path, *, manual_retry: bool = False) -> RecordingOutcome:
    details = {}
    try:
        text, _timings, stop_requested_ms = transcribe(audio_path, details=details)
        if text:
            if manual_retry:
                wait_for_shortcut_release()
            try:
                type_ms, inserted, refusal_reason, paste_phases, paste_target = type_text(text)
            except Exception as exc:
                report_delivery("failed", f"error={exc}")
                raise
            target = re.search(r"\bpaste_target_class=(\S+)", paste_target)
            details.update(destination=target[1] if target else None,
                           delivery="shortcut_sent" if inserted else "refused")
            delivery_details = format_delivery_timing(
                _timings, stop_requested_ms, type_ms, paste_phases
            )
            if refusal_reason:
                delivery_details += f" refusal_reason={refusal_reason}"
            if paste_target:
                delivery_details += f" {paste_target}"
            label = (
                "Paste shortcut sent (unconfirmed)"
                if paste_phases is not None or paste_target
                else "Desktop delivery timing"
            )
            log(f"{label}: {delivery_details}")
            report_delivery(
                "complete" if inserted else "refused",
                delivery_details,
            )
            if not inserted:
                return RecordingOutcome.REFUSED
        else:
            details["delivery"] = "empty"
            log("Whisper returned an empty transcription")
            if manual_retry:
                notify_retry("No speech detected in the cancelled recording.")
        return RecordingOutcome.COMPLETE
    except Exception as exc:
        log(f"Desktop dictation failed: {exc}", error=True)
        if isinstance(exc.__cause__, urllib.error.HTTPError) and exc.__cause__.code in (400, 413, 415, 422):
            details.update(read_recording_metadata(audio_path))
            details.update(delivery="rejected", http_status=exc.__cause__.code)
            return RecordingOutcome.REFUSED
        return RecordingOutcome.RETRY
    finally:
        if details and audio_path.parent.name == "queue" and audio_path.is_file():
            try:
                save_metadata(audio_path, details)
            except OSError as exc:
                log(f"Could not save transcription metadata: {exc}", error=True)


def settle_recording(recording: Path, outcome: RecordingOutcome, queue_dir: Path) -> None:
    if outcome == RecordingOutcome.REFUSED:
        target = archive_recording(recording, "whisper", queue_dir.parent / "failed")
        log(f"Delivery failed; kept {target} for manual recovery")
    else:
        archive_recording(recording, "whisper", queue_dir.parent / "history")


def run_queue(queue_dir: Path, current_recording: Path, wakeup_fd: int) -> None:
    initial_delay = float(os.environ.get("ASSISTANT_QUEUE_RETRY_INITIAL_S", "1"))
    max_delay = float(os.environ.get("ASSISTANT_QUEUE_RETRY_MAX_S", "30"))
    retry_delay = initial_delay
    pending_move: tuple[Path, RecordingOutcome] | None = None
    os.set_blocking(wakeup_fd, False)
    wakeup = select.poll()
    wakeup.register(wakeup_fd, select.POLLIN)
    log(f"Queue worker ready pid={os.getpid()}; waiting for completed recordings or server startup")
    while True:
        # Consume old wakeups before scanning, not after: a completion that
        # races the scan must leave a notification for the wait below.
        try:
            os.read(wakeup_fd, 65536)
        except BlockingIOError:
            pass
        recordings = sorted(queue_dir.glob("recording-*.wav"))
        try:
            active_path = current_recording.read_text().strip()
        except FileNotFoundError:
            active_path = ""
        warn_low_space(queue_dir)
        recording = None
        for path in recordings:
            if str(path) == active_path:
                continue
            # Stop publishes metadata before clearing current-audio-path. After
            # a reboot the runtime marker vanishes, but an unfinished WAV remains.
            if not path.with_suffix(".json").exists():
                try:
                    recover_interrupted(path, "whisper")
                except OSError as exc:
                    log(f"Could not recover {path}: {exc}", error=True)
                continue
            if recording is None:
                recording = path
        if recording is None:
            wakeup.poll()
            retry_delay = initial_delay
        else:
            try:
                size = recording.stat().st_size
            except FileNotFoundError:
                continue
            if size <= WAV_HEADER_BYTES:
                recording.unlink(missing_ok=True)
                recording.with_suffix(".json").unlink(missing_ok=True)
                continue
            outcome = (
                pending_move[1] if pending_move is not None and pending_move[0] == recording
                else process_recording(recording)
            )
            if outcome != RecordingOutcome.RETRY:
                try:
                    settle_recording(recording, outcome, queue_dir)
                except OSError as exc:
                    pending_move = (recording, outcome) if recording.exists() else None
                    log(f"Could not finish moving {recording}: {exc}", error=True)
                else:
                    pending_move = None
                    retry_delay = initial_delay
                    continue
            else:
                log(
                    f"Queue paused after failed transcription; preserved {recording}; "
                    f"retrying in {retry_delay:g}s or when woken",
                    error=True,
                )
            if wakeup.poll(round(retry_delay * 1000)):
                log("Queue wakeup received; retrying pending recording now")
                retry_delay = initial_delay
            else:
                retry_delay = min(max_delay, 2 * retry_delay)


def main() -> int:
    if sys.argv[1:] == ["--retry-cancelled"]:
        return retry_latest_cancelled()
    if len(sys.argv) == 5 and sys.argv[1] == "--queue":
        run_queue(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]))
        return 0
    if len(sys.argv) == 2:
        return process_recording(Path(sys.argv[1]))
    log(f"Usage: {Path(sys.argv[0]).name} AUDIO_FILE | --retry-cancelled", error=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
