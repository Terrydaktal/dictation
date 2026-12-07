#!/usr/bin/env python3
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
import urllib.error
import urllib.request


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
        with urllib.request.urlopen(request, timeout=5):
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


def transcribe(audio_path: Path) -> tuple[str, dict[str, int], int]:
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
    audio_data = audio_path.read_bytes()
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
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        details = exc.read().decode(errors="replace")
        raise RuntimeError(f"Whisper server returned HTTP {exc.code}: {details}") from exc
    elapsed_ms = round((time.monotonic() - started) * 1000)
    text = str(payload.get("text", "")).strip()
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
        f"whisper_round_trip_ms={elapsed_ms} text={text!r}"
    )
    return text, timings, stop_requested_ms


def type_text(text: str) -> tuple[int, bool, str]:
    started = time.monotonic()
    result = subprocess.run(
        [str(TYPE_HELPER)], input=text, text=True, capture_output=True, check=False
    )
    elapsed_ms = round((time.monotonic() - started) * 1000)
    if result.returncode == 0:
        log(f"Desktop transcription typed with ydotool type_ms={elapsed_ms}")
        return elapsed_ms, True, ""

    details = (result.stderr or result.stdout).strip()
    if result.returncode == 5:
        log(f"{details} type_ms={elapsed_ms}", error=True)
        reason = (
            "modifier_pressed_during_typing"
            if "during typing" in details
            else "modifier_key_held_before_typing"
        )
        return elapsed_ms, False, reason
    raise RuntimeError(details or f"Typing helper exited with status {result.returncode}")


def format_delivery_timing(
    timings: dict[str, int], stop_requested_ms: int, type_ms: int
) -> str:
    total_ms = (
        max(0, round(time.time() * 1000) - stop_requested_ms)
        if stop_requested_ms >= 0
        else -1
    )
    stop_to_upload_ms = timings.get("client_stop_to_upload_ms", -1)
    server_total_ms = timings.get("server_total_ms", -1)
    measured_values = (stop_to_upload_ms, server_total_ms, type_ms)
    if total_ms >= 0 and all(value >= 0 for value in measured_values):
        client_overhead_ms = total_ms - sum(measured_values)
        if client_overhead_ms >= 0:
            return (
                f"total_ms={total_ms} "
                f"(client_stop_to_upload_ms={stop_to_upload_ms} + "
                "client_network_and_delivery_overhead_ms="
                f"{client_overhead_ms} + server_total_ms={server_total_ms} + "
                f"client_paste_ms={type_ms})"
            )
    return f"total_ms={total_ms} client_paste_ms={type_ms}"


def process_recording(audio_path: Path) -> int:
    try:
        text, _timings, stop_requested_ms = transcribe(audio_path)
        if text:
            try:
                type_ms, inserted, refusal_reason = type_text(text)
            except Exception as exc:
                report_delivery("failed", f"error={exc}")
                raise
            delivery_details = format_delivery_timing(
                _timings, stop_requested_ms, type_ms
            )
            if refusal_reason:
                delivery_details += f" refusal_reason={refusal_reason}"
            log(f"Desktop delivery timing {delivery_details}")
            report_delivery(
                "complete" if inserted else "refused",
                delivery_details,
            )
        else:
            log("Whisper returned an empty transcription")
        return 0
    except Exception as exc:
        log(f"Desktop dictation failed: {exc}", error=True)
        return 1


def run_queue(queue_dir: Path, current_recording: Path, wakeup_fd: int) -> None:
    initial_delay = float(os.environ.get("ASSISTANT_QUEUE_RETRY_INITIAL_S", "1"))
    max_delay = float(os.environ.get("ASSISTANT_QUEUE_RETRY_MAX_S", "30"))
    retry_delay = initial_delay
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
        recording = next((path for path in recordings if str(path) != active_path), None)
        if recording is None:
            wakeup.poll()
            retry_delay = initial_delay
        elif process_recording(recording) == 0:
            recording.unlink(missing_ok=True)
            recording.with_suffix(".json").unlink(missing_ok=True)
            retry_delay = initial_delay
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
    if len(sys.argv) == 5 and sys.argv[1] == "--queue":
        run_queue(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]))
        return 0
    if len(sys.argv) == 2:
        return process_recording(Path(sys.argv[1]))
    log(f"Usage: {Path(sys.argv[0]).name} AUDIO_FILE", error=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
