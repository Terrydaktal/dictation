"""Display a silent cue once the live recorder has written real samples."""

from pathlib import Path
import subprocess
import sys
import time


def notify_when_ready(audio: Path, current: Path) -> None:
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        try:
            if current.read_text().strip() != str(audio):
                return
        except FileNotFoundError:
            return
        try:
            ready = audio.stat().st_size > 44
        except FileNotFoundError:
            ready = False
        if ready:
            try:
                subprocess.run(
                    [
                        "notify-send", "--app-name=Dictation", "--expire-time=800",
                        "--hint=boolean:transient:true", "--hint=boolean:suppress-sound:true",
                        "--icon=audio-input-microphone", "Recording ready",
                    ],
                    timeout=0.4, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            return
        time.sleep(0.015 if deadline - time.monotonic() > 3.8 else 0.08)


if __name__ == "__main__":
    notify_when_ready(Path(sys.argv[1]), Path(sys.argv[2]))
