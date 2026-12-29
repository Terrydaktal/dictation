import fcntl
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path


HISTORY_LIMIT = 20
WAV_HEADER_BYTES = 44
LOW_SPACE_BYTES = 500 * 1024 * 1024
_last_warning = None


def desktop_state_root() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "assistant-desktop-dictation"


def warn_low_space(directory: Path) -> None:
    global _last_warning
    try:
        if shutil.disk_usage(directory).free >= LOW_SPACE_BYTES:
            return
        now = time.monotonic()
        if _last_warning is not None and now - _last_warning < 300:
            return
        _last_warning = now
        message = "Less than 500 MiB free. Free up space to keep recording. Pending audio is not auto-deleted."
        print(f"WARNING: {message}", file=sys.stderr, flush=True)
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", "Dictation: low storage", message], timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def save_metadata(audio: Path, metadata: dict) -> None:
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=audio.parent, delete=False)
    try:
        with tmp:
            json.dump(metadata, tmp, ensure_ascii=False, indent=2)
        Path(tmp.name).replace(audio.with_suffix(".json"))
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def archive_recording(audio: Path, backend: str, history: Path | None = None, *, metadata=None) -> Path:
    if history is None:
        history = desktop_state_root() / "history"
    history.mkdir(mode=0o700, exist_ok=True, parents=True)
    with (history / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = history / f"{audio.stem}-{backend}.wav"
        info = dict(metadata or {})
        sidecar = audio.with_suffix(".json")
        if sidecar.is_file():
            try:
                stored = json.loads(sidecar.read_text())
                if isinstance(stored, dict):
                    info = {**stored, **info}
            except (OSError, ValueError):
                pass
        info.setdefault("backend", backend)
        info.setdefault("outcome", "completed" if history.name == "history" else history.name)
        try:
            with wave.open(str(audio)) as stream:
                duration = round(stream.getnframes() * 1000 / stream.getframerate())
        except (wave.Error, EOFError, OSError, ZeroDivisionError):
            duration = max(0, (audio.stat().st_size - WAV_HEADER_BYTES) // 32)
        info.setdefault("recording_duration_ms", duration)
        info.setdefault("recording_started_at_ms", audio.stat().st_mtime_ns // 1_000_000 - duration)
        audio.chmod(0o600)
        audio.rename(target)
        # A metadata failure must never put a delivered recording back into the FIFO.
        try:
            save_metadata(target, info)
            sidecar.unlink(missing_ok=True)
        except OSError as exc:
            print(f"WARNING: could not save recording metadata: {exc}", file=sys.stderr)
        recordings = sorted(
            (path for path in history.glob("recording-*.wav") if path.is_file()),
            reverse=True,
        )
        for path in recordings[HISTORY_LIMIT:]:
            path.unlink(missing_ok=True)
            path.with_suffix(".json").unlink(missing_ok=True)
        return target


def recover_interrupted(audio: Path, backend: str) -> Path | None:
    """Repair size fields only for known PCM captures. Never enqueue an orphan."""
    size = audio.stat().st_size
    if size <= WAV_HEADER_BYTES:
        audio.unlink()
        return None
    repaired = False
    with audio.open("r+b") as stream:
        header = stream.read(12)
        if header[:4] == b"RIFF" and header[8:12] == b"WAVE" and size - 8 <= 0xFFFFFFFF:
            pcm = False
            while stream.tell() + 8 <= size:
                chunk, length = struct.unpack("<4sI", stream.read(8))
                offset = stream.tell()
                if chunk == b"fmt " and length >= 16:
                    pcm = stream.read(16) == struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
                if chunk == b"data" and pcm:
                    count = (size - offset) & ~1
                    stream.seek(offset - 4)
                    stream.write(struct.pack("<I", count))
                    stream.seek(4)
                    stream.write(struct.pack("<I", offset + count - 8))
                    repaired = True
                    break
                stream.seek(offset + length + length % 2)
    return archive_recording(audio, backend, desktop_state_root() / "recovered",
                             metadata={"header_repaired": repaired})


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
