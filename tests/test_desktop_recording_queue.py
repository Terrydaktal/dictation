import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

# Fixtures never open audio devices, contact a server, or invoke a typing tool.
RECORDER = r"""
import json
import os
import signal
import sys
import time
from pathlib import Path

def stop(*_):
    if os.environ.get('FAKE_FLUSH_ON_STOP'):
        with open(sys.argv[-1], 'ab', buffering=0) as output:
            output.write(b'\x01\x00' * 800)
    if os.environ.get('FAKE_HOLD_STOP'):
        root = Path(os.environ['FAKE_ROOT'])
        (root / 'recorder-stopping').touch()
        while not (root / 'allow-stop').exists():
            time.sleep(0.01)
    sys.exit(0)

signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if '-l' in sys.argv:
    if os.environ.get('FAKE_ALSA_LIST_FAIL'):
        print('fixture ALSA device enumeration failed', file=sys.stderr)
        sys.exit(1)
    print(os.environ.get('FAKE_ALSA_LIST', 'card 3: Microphone [Yeti Stereo Microphone], device 0: USB Audio [USB Audio]'))
    sys.exit(0)
with (Path(os.environ['FAKE_ROOT']) / 'recorder-commands').open('a') as commands:
    commands.write(json.dumps(sys.argv) + '\n')
empty = Path(sys.argv[0]).name == 'pw-record' and os.environ.get('FAKE_EMPTY_PIPEWIRE')
with open(sys.argv[-1], 'wb', buffering=0) as output:
    output.write(b'RIFF' + b'\x00' * 40)
    if Path(sys.argv[0]).name == 'pw-record':
        time.sleep(float(os.environ.get('FAKE_PIPEWIRE_START_DELAY', '0')))
    while True:
        if not empty:
            output.write(b'\x00' * 1600)
        time.sleep(0.02)
"""

CLIENT = r"""
import os
import runpy
import sys
from pathlib import Path

root = Path(os.environ['FAKE_ROOT'])
if '--transcribe-file' in sys.argv:
    audio = Path(sys.argv[-1])
    (root / 'rambler-capture.wav').write_bytes(audio.read_bytes())
    (root / 'rambler-uploads').write_text(str(audio) + '\n')
    sys.exit(0)
client_script = sys.argv[sys.argv.index('python') + 1]
client = runpy.run_path(client_script)

def process_recording(audio):
    with (root / 'attempts').open('a') as output:
        output.write(audio.name + '\n')
    if not (root / 'server-ready').exists():
        return 1
    if (root / 'refuse-paste').exists():
        return 3
    with (root / 'served').open('a') as output:
        output.write(audio.name + '\n')
    with (root / 'worker-pids').open('a') as output:
        output.write(f'{os.getpid()}\n')
    return 0

run_queue = client['run_queue']
run_queue.__globals__['process_recording'] = process_recording
assert sys.argv[-4] == '--queue'
run_queue(Path(sys.argv[-3]), Path(sys.argv[-2]), int(sys.argv[-1]))
"""

NOTIFY = r"""
import json
import os
import sys
from pathlib import Path
with (Path(os.environ['FAKE_ROOT']) / 'ready-cues').open('a') as output:
    output.write(json.dumps(sys.argv[1:]) + '\n')
"""

OSD = r"""
import json
import os
import sys
from pathlib import Path
if os.environ.get("FAKE_OSD_FAIL"):
    sys.exit(1)
with (Path(os.environ["FAKE_ROOT"]) / "ready-cues").open("a") as output:
    output.write(json.dumps(sys.argv[1:]) + "\n")
"""


@unittest.skipUnless(sys.platform == "linux" and shutil.which("flock"), "Linux flock required")
class DesktopRecordingQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="assistant-queue-test-")
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.runtime = self.root / "runtime" / "assistant-desktop-dictation"
        self.queue = self.root / "state" / "assistant-desktop-dictation" / "queue"
        self.runtime.mkdir(parents=True)
        self.queue.mkdir(parents=True)
        self.processes = []
        self.output = (self.root / "process.log").open("wb")
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "XDG_RUNTIME_DIR": str(self.root / "runtime"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "FAKE_ROOT": str(self.root),
            "ASSISTANT_QUEUE_RETRY_INITIAL_S": "30",
            "ASSISTANT_QUEUE_RETRY_MAX_S": "30",
            "ASSISTANT_PIPEWIRE_HEALTH_DELAY_S": "0.1",
            "ASSISTANT_PIPEWIRE_STARTUP_TIMEOUT_MS": "700",
            "ASSISTANT_ALSA_DEVICE": "plughw:fake,0",
            "ASSISTANT_RECORDING_READY_CUE": "0",
            "XDG_CURRENT_DESKTOP": "KDE",
        }
        self.env.pop("FAKE_EMPTY_PIPEWIRE", None)
        self.env.pop("FAKE_HOLD_STOP", None)
        self.env.pop("FAKE_PIPEWIRE_START_DELAY", None)
        self.env.pop("FAKE_ALSA_LIST_FAIL", None)
        self.env.pop("FAKE_ALSA_LIST", None)
        self.env.pop("FAKE_FLUSH_ON_STOP", None)
        self.env.pop("ASSISTANT_PIPEWIRE_LATENCY_MS", None)
        self.env.pop("ASSISTANT_RECORDING_TAIL_MS", None)
        for name, program in (("pw-record", RECORDER), ("arecord", RECORDER), ("uv", CLIENT),
                              ("notify-send", NOTIFY), ("busctl", OSD)):
            path = self.bin / name
            path.write_text(f"#!{sys.executable}\n" + program)
            path.chmod(0o755)

    def tearDown(self):
        # Every child belongs to a new session created by this test, including
        # nohup workers and recorders which outlive their toggle parent.
        for proc in self.processes:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for proc in self.processes:
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=2)
        self.output.close()
        self.temp.cleanup()

    def launch(self, script, *args, backend="whisper"):
        proc = subprocess.Popen(
            [str(ROOT / backend / script), *args],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=self.output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            umask=0o022,
        )
        self.processes.append(proc)
        return proc

    def toggle(self):
        proc = self.launch("toggle.sh")
        self.assertEqual(proc.wait(timeout=2), 0)

    def wait_for(self, predicate, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for isolated fixture state")

    def lines(self, name):
        path = self.root / name
        return path.read_text().splitlines() if path.exists() else []

    def start_recording(self):
        self.toggle()
        path = Path((self.runtime / "current-audio-path").read_text().strip())
        self.wait_for(lambda: path.exists() and path.stat().st_size > 44)
        return path

    def assert_action_lock_free(self):
        with (self.runtime / "recorder-action.lock").open("a") as lock:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    time.sleep(0.01)
            self.fail("Background process inherited the recorder action lock")

    def wait_for_retry(self):
        logs = (self.queue.parent / "dictation.log", self.root / "process.log")
        self.wait_for(
            lambda: any(log.exists() and "retrying in 30s" in log.read_text() for log in logs)
        )

    def add_completed(self, name):
        path = self.queue / name
        path.write_bytes(b"RIFF" + b"\x00" * 160)
        path.with_suffix(".json").write_text("{}")
        return path

    def test_pipewire_requests_low_latency_without_changing_audio_format(self):
        audio = self.start_recording()
        command = json.loads(self.lines("recorder-commands")[0])
        self.assertEqual(Path(command[0]).name, "pw-record")
        self.assertEqual(command[1:], [
            "--latency", "10ms", "--container", "wav", "--format", "s16",
            "--rate", "16000", "--channels", "1", str(audio),
        ])
        self.toggle()
        self.assertTrue(audio.exists())

    def test_pipewire_latency_can_be_increased_or_left_automatic(self):
        for value in ("20", "0"):
            with self.subTest(value=value):
                self.env["ASSISTANT_PIPEWIRE_LATENCY_MS"] = value
                self.start_recording()
                command = json.loads(self.lines("recorder-commands")[-1])
                if value == "0":
                    self.assertNotIn("--latency", command)
                else:
                    self.assertEqual(command[command.index("--latency") + 1], "20ms")
                self.toggle()

    def test_invalid_pipewire_latency_does_not_break_recording_or_stop(self):
        for value in ("invalid", "-1", "1001", "08"):
            with self.subTest(value=value):
                self.env["ASSISTANT_PIPEWIRE_LATENCY_MS"] = value
                audio = self.start_recording()
                command = json.loads(self.lines("recorder-commands")[-1])
                self.assertEqual(command[command.index("--latency") + 1], "10ms")
                self.assertIn(
                    f"invalid ASSISTANT_PIPEWIRE_LATENCY_MS='{value}'",
                    (self.queue.parent / "dictation.log").read_text(),
                )
                self.toggle()
                self.assertTrue(audio.with_suffix(".json").exists())
                self.assertFalse((self.runtime / "recorder.pid").exists())

    def test_recording_and_metadata_are_private_even_while_offline(self):
        self.queue.chmod(0o755)
        audio = self.start_recording()
        self.assertEqual(self.queue.stat().st_mode & 0o777, 0o700)
        self.assertEqual(audio.stat().st_mode & 0o777, 0o600)
        self.toggle()
        self.wait_for_retry()
        self.assertEqual(audio.stat().st_mode & 0o777, 0o600)
        self.assertEqual(audio.with_suffix(".json").stat().st_mode & 0o777, 0o600)

    def test_worker_recreates_private_queue(self):
        self.queue.rmdir()
        self.launch("queue-worker.sh")
        self.wait_for((self.runtime / "worker-wakeup.fifo").exists)
        self.assertEqual(self.queue.stat().st_mode & 0o777, 0o700)

    def test_offline_worker_does_not_inherit_recording_lock(self):
        audio = self.start_recording()
        self.toggle()
        self.wait_for(lambda: audio.name in self.lines("attempts"))
        self.assertTrue(audio.exists())
        self.assertTrue(audio.with_suffix(".json").exists())
        self.assert_action_lock_free()

    def test_next_recording_stops_while_backlog_is_offline(self):
        first = self.start_recording()
        self.toggle()
        self.wait_for_retry()
        second = self.start_recording()
        self.toggle()
        self.assertFalse((self.runtime / "recorder.pid").exists())
        self.assertFalse((self.runtime / "current-audio-path").exists())
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())
        self.assertTrue(second.with_suffix(".json").exists())

    def test_stop_keeps_real_samples_after_the_stop_press(self):
        audio = self.start_recording()
        size_before_stop = audio.stat().st_size
        self.toggle()
        metadata = json.loads(audio.with_suffix(".json").read_text())
        self.assertGreaterEqual(metadata["stop_finalize_ms"], 200)
        # Fake capture writes 1600 bytes every 20 ms, including during the tail.
        self.assertGreaterEqual(audio.stat().st_size - size_before_stop, 8 * 1600)

    def test_ready_cue_waits_for_samples_and_is_silent(self):
        self.env.update(ASSISTANT_RECORDING_READY_CUE="1", FAKE_PIPEWIRE_START_DELAY="0.25",
                        FAKE_OSD_FAIL="1")
        self.toggle()
        path = Path((self.runtime / "current-audio-path").read_text().strip())
        self.wait_for(path.exists)
        self.assertEqual(path.stat().st_size, 44)
        self.assertEqual(self.lines("ready-cues"), [])
        self.wait_for(lambda: bool(self.lines("ready-cues")))
        args = json.loads(self.lines("ready-cues")[0])
        self.assertIn("--hint=boolean:suppress-sound:true", args)
        self.assertIn("Recording ready", args)
        self.toggle()

    def test_plasma_ready_cue_logs_sample_observation_and_skips_notification(self):
        self.env.update(ASSISTANT_RECORDING_READY_CUE="1", FAKE_PIPEWIRE_START_DELAY="0.12")
        self.toggle()
        log = self.queue.parent / "dictation.log"
        self.wait_for(lambda: "cue=plasma-osd" in log.read_text())
        cues = self.lines("ready-cues")
        self.assertEqual(len(cues), 1)
        self.assertEqual(json.loads(cues[0])[-4:], [
            "showText", "ss", "audio-input-microphone", "Recording ready",
        ])
        delay = log.read_text().split("first_audio_observed_ms=")[1].split()[0]
        self.assertGreaterEqual(int(delay), 120)
        self.toggle()

    def test_direct_alsa_fallback_does_not_inherit_action_lock(self):
        self.env["FAKE_EMPTY_PIPEWIRE"] = "1"
        self.toggle()
        backend = self.runtime / "recorder-backend"
        self.wait_for(lambda: backend.exists() and backend.read_text().startswith("alsa:"))
        self.assert_action_lock_free()
        audio = Path((self.runtime / "current-audio-path").read_text().strip())
        self.wait_for(lambda: audio.stat().st_size > 44)
        self.toggle()
        self.assertFalse((self.runtime / "recorder.pid").exists())

    def test_slow_healthy_pipewire_is_not_killed_at_the_first_header_only_check(self):
        self.env["FAKE_PIPEWIRE_START_DELAY"] = "0.35"
        audio = self.start_recording()
        backend = self.runtime / "recorder-backend"
        self.assertEqual(backend.read_text().strip(), "pipewire")
        log = self.queue.parent / "dictation.log"
        self.wait_for(lambda: "health check passed" in log.read_text())
        self.assertIn("PipeWire still starting", log.read_text())
        self.assertNotIn("Stopping PipeWire", log.read_text())
        self.toggle()
        self.assertTrue(audio.exists())
        self.assertTrue(audio.with_suffix(".json").exists())

    def test_stop_during_startup_grace_does_not_wait_or_restart_recording(self):
        self.env["FAKE_PIPEWIRE_START_DELAY"] = "0.5"
        self.toggle()
        log = self.queue.parent / "dictation.log"
        self.wait_for(lambda: "PipeWire still starting" in log.read_text())
        started = time.monotonic()
        self.toggle()
        self.assertLess(time.monotonic() - started, 0.5)
        time.sleep(0.75)
        self.assertFalse((self.runtime / "recorder.pid").exists())
        self.assertFalse((self.runtime / "current-audio-path").exists())
        self.assertNotIn("Using direct ALSA fallback", log.read_text())
        self.assertEqual(self.lines("attempts"), [])

    def test_audio_arriving_while_fallback_waits_for_lock_is_not_overwritten(self):
        self.env["ASSISTANT_PIPEWIRE_STARTUP_TIMEOUT_MS"] = "150"
        self.env["FAKE_PIPEWIRE_START_DELAY"] = "0.4"
        with (self.runtime / "recorder-action.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.toggle()
            audio = Path((self.runtime / "current-audio-path").read_text().strip())
            log = self.queue.parent / "dictation.log"
            self.wait_for(lambda: "trying direct ALSA" in log.read_text())
            self.wait_for(lambda: audio.stat().st_size > 44)
        self.wait_for(lambda: "produced audio before fallback" in log.read_text())
        self.assertEqual((self.runtime / "recorder-backend").read_text().strip(), "pipewire")
        self.assertNotIn("Stopping PipeWire", log.read_text())
        self.toggle()
        self.assertTrue(audio.exists())

    def test_alsa_device_is_discovered_without_a_manual_override(self):
        self.env["FAKE_EMPTY_PIPEWIRE"] = "1"
        self.env.pop("ASSISTANT_ALSA_DEVICE")
        audio = self.start_recording()
        self.assertEqual((self.runtime / "recorder-backend").read_text().strip(), "alsa:plughw:3,0")
        self.toggle()
        self.assertTrue(audio.exists())

    def test_audio_flushed_during_fallback_stop_is_not_overwritten(self):
        self.env["FAKE_EMPTY_PIPEWIRE"] = "1"
        self.env["FAKE_FLUSH_ON_STOP"] = "1"
        self.toggle()
        audio = Path((self.runtime / "current-audio-path").read_text().strip())
        log = self.queue.parent / "dictation.log"
        self.wait_for(lambda: "preserving it instead of overwriting" in log.read_text())
        self.assertGreater(audio.stat().st_size, 44)
        self.assertEqual((self.runtime / "recorder-backend").read_text().strip(), "pipewire-finalized")
        self.toggle()
        self.assertTrue(audio.exists())
        self.assertTrue(audio.with_suffix(".json").exists())

    def test_alsa_fallback_can_select_a_non_yeti_microphone(self):
        self.env["FAKE_EMPTY_PIPEWIRE"] = "1"
        self.env["FAKE_ALSA_LIST"] = "card 2: Generic [HD Audio], device 2: Analog [Analog]"
        self.env.pop("ASSISTANT_ALSA_DEVICE")
        audio = self.start_recording()
        self.assertEqual((self.runtime / "recorder-backend").read_text().strip(), "alsa:plughw:2,2")
        self.toggle()
        self.assertTrue(audio.exists())

    def test_alsa_lookup_errors_are_logged_instead_of_silently_suppressed(self):
        self.env["FAKE_EMPTY_PIPEWIRE"] = "1"
        self.env["FAKE_ALSA_LIST_FAIL"] = "1"
        self.env.pop("ASSISTANT_ALSA_DEVICE")
        self.toggle()
        log = self.queue.parent / "dictation.log"
        self.wait_for(lambda: "fallback could not start" in log.read_text())
        self.assertIn("lookup failed status=1", log.read_text())
        self.assertIn("fixture ALSA device enumeration failed", log.read_text())
        self.toggle()
        self.assertEqual(self.lines("attempts"), [])

    def test_wakeup_interrupts_thirty_second_backoff_and_drains_fifo(self):
        first = self.add_completed("recording-001.wav")
        second = self.add_completed("recording-002.wav")
        self.launch("queue-worker.sh")
        self.wait_for_retry()
        self.assertTrue(first.exists())
        self.assertTrue(first.with_suffix(".json").exists())
        (self.root / "server-ready").touch()
        wakeup = self.launch("queue-worker.sh")
        self.assertEqual(wakeup.wait(timeout=2), 0)
        self.wait_for(lambda: not first.exists() and not second.exists())
        self.assertEqual(self.lines("served"), [first.name, second.name])
        self.assertEqual(len(set(self.lines("worker-pids"))), 1)
        self.assertFalse(first.with_suffix(".json").exists())
        self.assertFalse(second.with_suffix(".json").exists())
        history = self.queue.parent / "history"
        self.assertEqual(sorted(file.name for file in history.glob("*.wav")), [
            "recording-001-whisper.wav", "recording-002-whisper.wav",
        ])
        self.assertEqual((history / "recording-001-whisper.wav").read_bytes(), b"RIFF" + bytes(160))

    def test_refused_paste_is_preserved_outside_automatic_retries(self):
        audio = self.add_completed("recording-001.wav")
        (self.root / "server-ready").touch()
        (self.root / "refuse-paste").touch()
        self.launch("queue-worker.sh")
        preserved = self.queue.parent / "failed" / f"{audio.stem}-whisper.wav"
        self.wait_for(preserved.exists)
        self.assertFalse(audio.exists())
        self.assertEqual(self.lines("attempts"), [audio.name])
        self.assertFalse((self.queue.parent / "history").exists())

    def test_background_wakeup_resumes_existing_retry(self):
        audio = self.add_completed("recording-001.wav")
        self.launch("queue-worker.sh")
        self.wait_for_retry()
        (self.root / "server-ready").touch()
        wakeup = subprocess.run(
            [str(ROOT / "whisper" / "queue-worker.sh"), "--background"],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=True,
        )
        self.assertEqual(wakeup.returncode, 0)
        self.wait_for(lambda: not audio.exists())
        self.assertEqual(self.lines("served"), [audio.name])

    def test_rapid_recordings_are_all_served_once_in_order(self):
        (self.root / "server-ready").touch()
        recordings = []
        for _ in range(8):
            audio = self.start_recording()
            recordings.append(audio)
            self.toggle()
        self.wait_for(lambda: all(not audio.exists() for audio in recordings))
        self.assertEqual(self.lines("served"), [audio.name for audio in recordings])

    def test_recording_is_not_published_until_stop_finalization_completes(self):
        self.env["FAKE_HOLD_STOP"] = "1"
        audio = self.start_recording()
        stopping = self.launch("toggle.sh")
        self.wait_for(lambda: (self.root / "recorder-stopping").exists())
        (self.root / "server-ready").touch()
        wakeup = self.launch("queue-worker.sh")
        self.assertEqual(wakeup.wait(timeout=2), 0)
        time.sleep(0.1)
        self.assertEqual(self.lines("served"), [])
        self.assertTrue(audio.exists())
        (self.root / "allow-stop").touch()
        self.assertEqual(stopping.wait(timeout=2), 0)
        self.wait_for(lambda: not audio.exists())
        self.assertEqual(self.lines("served"), [audio.name])

    def test_minus_stops_whisper_and_routes_the_full_finalized_wav_to_rambler(self):
        self.env["FAKE_HOLD_STOP"] = "1"
        self.env["FAKE_FLUSH_ON_STOP"] = "1"
        (self.root / "server-ready").touch()
        audio = self.start_recording()
        stopping = self.launch("toggle.sh", backend="rambler")
        self.wait_for(lambda: (self.root / "recorder-stopping").exists())
        self.assertFalse((self.root / "rambler-uploads").exists())
        self.assertEqual(self.lines("attempts"), [])
        expected_audio = audio.read_bytes()

        (self.root / "allow-stop").touch()
        self.assertEqual(stopping.wait(timeout=2), 0)
        self.wait_for(lambda: (self.root / "rambler-uploads").is_file())
        target = self.root / "state" / "rambler-desktop-dictation" / "pending" / audio.name
        self.assertEqual(self.lines("rambler-uploads"), [str(target)])
        self.assertEqual((self.root / "rambler-capture.wav").read_bytes(), expected_audio)
        self.assertTrue(expected_audio.endswith(b"\x01\x00" * 800))
        self.assertFalse(audio.exists())
        self.assertFalse((self.runtime / "current-audio-path").exists())
        self.assertEqual(len(self.lines("recorder-commands")), 1)

        next_clip = self.add_completed("recording-next.wav")
        self.launch("queue-worker.sh")
        self.wait_for(lambda: not next_clip.exists())
        self.assertEqual(self.lines("served"), [next_clip.name])

    def test_cancel_archives_only_current_clip_and_is_idle_safe(self):
        queued = self.add_completed("recording-older.wav")
        audio = self.start_recording()
        for _ in range(2):
            self.assertEqual(self.launch("toggle.sh", "--cancel", backend="rambler").wait(timeout=2), 0)
        self.assertFalse(audio.exists())
        self.assertFalse(audio.with_suffix(".json").exists())
        saved = self.queue.parent / "cancelled" / f"{audio.stem}-whisper.wav"
        self.assertGreater(saved.stat().st_size, 44)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.queue.parent / "history").exists())
        self.assertFalse((self.runtime / "current-audio-path").exists())
        self.assertFalse((self.runtime / "recorder.pid").exists())
        self.assertTrue(queued.is_file())
        self.assertEqual(len(self.lines("recorder-commands")), 1)
        self.assertEqual(self.lines("rambler-uploads"), [])
        self.assertNotIn(audio.name, self.lines("attempts"))
        self.assert_action_lock_free()

    def test_cancel_never_queues_audio_when_archive_unavailable(self):
        (self.queue.parent / "cancelled").touch()
        audio = self.start_recording()
        self.assertEqual(self.launch("toggle.sh", "--cancel").wait(timeout=2), 0)
        self.assertFalse(audio.exists())
        self.assertTrue(audio.with_suffix(".cancelled").is_file())
        self.assertNotIn(audio.name, self.lines("attempts"))
        self.assertFalse((self.runtime / "current-audio-path").exists())

    def press_plus_with_rambler(self, *exchanges):
        sock = self.runtime.parent / "rambler-desktop-dictation" / "control.sock"
        sock.parent.mkdir()
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock))
            listener.listen()
            listener.settimeout(2)
            proc = self.launch("toggle.sh")
            for command, response in exchanges:
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(2)
                    self.assertEqual(conn.recv(256), (command + "\n").encode())
                    conn.sendall((response + "\n").encode())
            return proc.wait(timeout=2)

    def test_plus_hands_off_live_rambler_without_starting_another_recorder(self):
        self.assertEqual(self.press_plus_with_rambler(("stop-for-whisper", "handed-off")), 0)
        self.assertFalse((self.runtime / "current-audio-path").exists())
        self.assertEqual(self.lines("recorder-commands"), [])

    def test_plus_still_starts_whisper_with_idle_rambler(self):
        self.assertEqual(self.press_plus_with_rambler(("stop-for-whisper", "idle")), 0)
        self.wait_for(lambda: self.lines("recorder-commands"))
        self.assertTrue((self.runtime / "current-audio-path").exists())

    def test_plus_still_starts_whisper_with_older_idle_daemon(self):
        result = self.press_plus_with_rambler(("stop-for-whisper", "unknown"), ("status", "idle"))
        self.assertEqual(result, 0)
        self.wait_for(lambda: self.lines("recorder-commands"))
        self.assertTrue((self.runtime / "current-audio-path").exists())

    def test_plus_does_not_double_record_with_older_busy_daemon(self):
        result = self.press_plus_with_rambler(("stop-for-whisper", "unknown"), ("status", "recording"))
        self.assertNotEqual(result, 0)
        self.assertFalse((self.runtime / "current-audio-path").exists())
        self.assertEqual(self.lines("recorder-commands"), [])

    def test_retry_only_queries_status_during_rambler_recording(self):
        sock = self.runtime.parent / "rambler-desktop-dictation" / "control.sock"
        sock.parent.mkdir()
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock))
            listener.listen()
            listener.settimeout(2)
            proc = self.launch("transcribe-and-type.py", "--retry-cancelled")
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(2)
                self.assertEqual(conn.recv(256), b"status\n")
                conn.sendall(b"recording\n")
            self.assertEqual(proc.wait(timeout=2), 0)
        self.assertEqual(self.lines("ready-cues"), [])
        self.assertEqual(self.lines("recorder-commands"), [])

    def test_cancel_sends_only_cancel_to_a_running_daemon(self):
        sock = self.runtime.parent / "rambler-desktop-dictation" / "control.sock"
        sock.parent.mkdir()
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock))
            listener.listen()
            listener.settimeout(2)
            proc = self.launch("toggle.sh", "--cancel", backend="rambler")
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(2)
                self.assertEqual(conn.recv(256), b"cancel\n")
                conn.sendall(b"cancelled\n")
            self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.lines("recorder-commands"), [])

    def test_minus_without_an_active_whisper_recording_toggles_live_rambler(self):
        socat = self.bin / "socat"
        socat.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\nfrom pathlib import Path\n"
            "(Path(os.environ['FAKE_ROOT']) / 'rambler-command').write_text(sys.stdin.read())\n"
        )
        socat.chmod(0o755)
        sock = self.runtime.parent / "rambler-desktop-dictation" / "control.sock"
        sock.parent.mkdir()
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock))
            self.assertEqual(self.launch("toggle.sh", backend="rambler").wait(timeout=2), 0)
        self.assertEqual(self.lines("rambler-command"), ["toggle"])
        self.assertEqual(self.lines("rambler-uploads"), [])

    def test_idle_worker_can_be_woken_for_a_new_completed_recording(self):
        (self.root / "server-ready").touch()
        self.launch("queue-worker.sh")
        first = self.add_completed("recording-001.wav")
        self.launch("queue-worker.sh")
        self.wait_for(lambda: not first.exists())
        second = self.add_completed("recording-002.wav")
        self.launch("queue-worker.sh")
        self.wait_for(lambda: not second.exists())
        self.assertEqual(self.lines("served"), [first.name, second.name])

    def test_orphaned_capture_is_repaired_without_upload(self):
        audio = self.queue / "recording-001.wav"
        samples = b"\x01\x02" * 800
        with wave.open(str(audio), "wb") as stream:
            stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            stream.writeframes(samples)
        with audio.open("r+b") as stream:
            for offset in (4, 40):
                stream.seek(offset)
                stream.write(bytes(4))
        (self.root / "server-ready").touch()
        self.launch("queue-worker.sh")
        target = self.queue.parent / "recovered" / "recording-001-whisper.wav"
        self.wait_for(target.with_suffix(".json").exists)
        self.assertEqual(self.lines("attempts"), [])
        with wave.open(str(target)) as stream:
            self.assertEqual(stream.readframes(800), samples)
        info = json.loads(target.with_suffix(".json").read_text())
        self.assertEqual(info["recording_duration_ms"], 50)
        self.assertEqual(info["outcome"], "recovered")
        self.assertTrue(info["header_repaired"])

    def test_dead_recorder_is_not_submitted_on_stop(self):
        (self.root / "server-ready").touch()
        audio = self.start_recording()
        pid = int((self.runtime / "recorder.pid").read_text())
        os.kill(pid, signal.SIGKILL)
        self.wait_for(lambda: not Path(f"/proc/{pid}").exists())
        self.toggle()
        target = self.queue.parent / "recovered" / f"{audio.stem}-whisper.wav"
        self.wait_for(target.exists)
        self.assertEqual(self.lines("attempts"), [])

    def test_worker_does_not_upload_current_recording(self):
        audio = self.add_completed("recording-001.wav")
        marker = self.runtime / "current-audio-path"
        marker.write_text(str(audio))
        (self.root / "server-ready").touch()
        self.launch("queue-worker.sh")
        time.sleep(0.1)
        self.assertTrue(audio.exists())
        self.assertEqual(self.lines("served"), [])
        marker.unlink()
        self.launch("queue-worker.sh")
        self.wait_for(lambda: not audio.exists())
        self.assertEqual(self.lines("served"), [audio.name])


if __name__ == "__main__":
    unittest.main()
