import fcntl
import os
import sys
from pathlib import Path


HISTORY_LIMIT = 20
WAV_HEADER_BYTES = 44


def desktop_state_root() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "assistant-desktop-dictation"


def archive_recording(audio: Path, backend: str, history: Path | None = None) -> Path:
    if history is None:
        history = desktop_state_root() / "history"
    history.mkdir(mode=0o700, exist_ok=True, parents=True)
    with (history / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = history / f"{audio.stem}-{backend}.wav"
        audio.rename(target)
        recordings = sorted(
            (path for path in history.glob("recording-*.wav") if path.is_file()),
            reverse=True,
        )
        for path in recordings[HISTORY_LIMIT:]:
            path.unlink(missing_ok=True)
        return target


def archive_cancelled(audio: Path, backend: str) -> Path | None:
    if audio.stat().st_size <= WAV_HEADER_BYTES:
        audio.unlink()
        return None
    audio.chmod(0o600)
    return archive_recording(audio, backend, desktop_state_root() / "cancelled")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--cancel-whisper":
        raise SystemExit("Usage: recording_history.py --cancel-whisper AUDIO")
    archive_cancelled(Path(sys.argv[2]), "whisper")
