"""Display a silent cue once the live recorder has written real samples."""

import os
from pathlib import Path
import subprocess
import sys
import time


def show_ready() -> str:
    # Plasma's volume-style indicator works even when notification popups are muted.
    if "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").split(":"):
        try:
            result = subprocess.run(
                [
                    "busctl", "--user", "--auto-start=no", "call", "org.kde.plasmashell",
                    "/org/kde/osdService", "org.kde.osdService", "showText", "ss",
                    "audio-input-microphone", "Recording ready",
                ],
                timeout=0.4, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if result.returncode == 0:
                return "plasma-osd"
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        result = subprocess.run(
            [
                "notify-send", "--app-name=Dictation", "--expire-time=800",
                "--hint=boolean:transient:true", "--hint=boolean:suppress-sound:true",
                "--icon=audio-input-microphone", "Recording ready",
            ],
            timeout=0.4, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return "notification" if result.returncode == 0 else "unavailable"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"


def notify_when_ready(audio: Path, current: Path, started_ms: int) -> None:
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        try:
            if current.read_text().strip() != str(audio):
                return
        except FileNotFoundError:
            return
        try:
            size = audio.stat().st_size
        except FileNotFoundError:
            size = 0
        if size > 44:
            observed_ms = time.time_ns() // 1_000_000 - started_ms
            cue = show_ready()
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} - Recording ready "
                  f"first_audio_observed_ms={observed_ms} bytes={size} cue={cue} file={audio.name}")
            return
        time.sleep(0.015 if deadline - time.monotonic() > 3.8 else 0.08)


if __name__ == "__main__":
    notify_when_ready(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))
