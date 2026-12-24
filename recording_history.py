import fcntl
import os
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
