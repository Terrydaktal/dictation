import importlib.util
import json
import os
from pathlib import Path
import queue
import shutil
import tempfile
import threading
import unittest
from unittest import mock
import wave

DAEMON_PATH = Path(__file__).resolve().parent.parent / "rambler" / "stream-daemon.py"
SPEC = importlib.util.spec_from_file_location("rambler_stream_daemon", DAEMON_PATH)
assert SPEC and SPEC.loader
daemon_mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(daemon_mod)


class _FakeResponse:
    def __init__(self, status_code=200, headers=None, trailers=None, raw_chunks=()):
        self.status_code = status_code
        self.headers = headers or {}
        self.extensions = {"trailers": trailers} if trailers is not None else {}
        self._raw_chunks = list(raw_chunks)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def iter_raw(self):
        yield from self._raw_chunks


class _FakeClient:
    def __init__(self, response, consume_content=True):
        self._response = response
        self._consume_content = consume_content

    def stream(self, _method, _url, headers=None, content=None):
        if self._consume_content and content is not None:
            for _ in content:
                pass
        return self._response


def _make_stub_segment():
    seg = object.__new__(daemon_mod.S3Segment)
    seg.index = 0
    seg._pool = mock.MagicMock()
    seg.started_monotonic = 0.0
    seg.pcm_bytes = 0
    seg.ogg_bytes = 0
    seg.max_rms = 0.0
    seg._recent_rms = daemon_mod.deque(maxlen=daemon_mod.TAIL_RMS_WINDOW_CHUNKS)
    seg.flushed_ms = -1
    seg.finished_ms = -1
    seg.text = ""
    seg.error = None
    seg.used_buffered_retry = False
    seg.last_call_stats = {}
    seg._ogg_q = queue.Queue()
    seg._ogg_backup = []
    seg._closed_input = threading.Event()
    seg._cancelled = threading.Event()
    seg._encoder_done = threading.Event()
    seg._done = threading.Event()
    return seg


class RamblerStreamDaemonTests(unittest.TestCase):
    def test_whisper_handoff_queues_all_segments_and_final_buffer_only_once(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}), \
                mock.patch.object(daemon_mod, "ACTIVE_DIR", Path(tmp) / "active"), \
                mock.patch.object(daemon_mod, "FAILED_DIR", Path(tmp) / "failed"), \
                mock.patch.object(daemon_mod, "ClientPool"), \
                mock.patch.object(daemon_mod, "S3Segment") as segment, \
                mock.patch.object(daemon_mod.LiveSession, "_launch_initial_recorder"), \
                mock.patch.object(daemon_mod.threading, "Thread"), \
                mock.patch.object(daemon_mod, "type_text") as paste, \
                mock.patch.object(daemon_mod, "transcribe_via_whisper") as fallback, \
                mock.patch.object(daemon_mod.subprocess, "run") as wake, \
                mock.patch.object(daemon_mod, "log"):
            now = daemon_mod.time.monotonic()
            first = mock.Mock(index=0, started_monotonic=now - daemon_mod.SEGMENT_HARD_S, text="earlier result")
            second = mock.Mock(index=1, started_monotonic=now)
            segment.side_effect = [first, second]
            daemon = daemon_mod.Daemon()
            self.assertEqual(daemon.handle_command("toggle"), "started\n")
            session = daemon._active
            before = b"\x01\x02" * (daemon_mod.PCM_CHUNK_BYTES // 2)
            after = b"\x03\x04" * (daemon_mod.PCM_CHUNK_BYTES // 2)
            tail = b"\x05\x06" * 15
            session._recorder = mock.Mock()
            session._recorder.stdout.read.side_effect = [before, after, tail, b""]

            def press_plus(_):
                self.assertEqual(daemon.handle_command("stop-for-whisper"), "handed-off\n")
                self.assertEqual(daemon.handle_command("stop-for-whisper"), "idle\n")

            second.write_pcm.side_effect = press_plus
            session._pump_and_finalize()
            first.write_pcm.assert_called_once_with(before)
            second.write_pcm.assert_called_once_with(after)
            for call in segment.call_args_list:
                self.assertTrue(call.kwargs["cancelled"].is_set())
            first.wait_done.assert_not_called()
            second.wait_done.assert_not_called()
            paste.assert_not_called()
            fallback.assert_not_called()
            self.assertFalse(session._wav_path.exists())
            queued, = (daemon_mod.desktop_state_root() / "queue").glob("recording-*.wav")
            with wave.open(str(queued)) as wav:
                self.assertEqual(wav.readframes(wav.getnframes()), before + after + tail)
            self.assertEqual(queued.stat().st_mode & 0o777, 0o600)
            meta = json.loads(queued.with_suffix(".json").read_text())
            self.assertEqual(meta["recording_started_at_ms"], session._started_ms)
            self.assertEqual(meta["stop_requested_at_ms"], session._stop_requested_ms)
            self.assertEqual(meta["stop_finalize_ms"], meta["recording_ready_at_ms"] - session._stop_requested_ms)
            wake.assert_called_once()
            worker = DAEMON_PATH.parents[1] / "whisper/queue-worker.sh"
            self.assertEqual(wake.call_args.args[0], [str(worker), "--background"])

    def test_cancel_archives_live_audio_without_delivery_or_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}), \
                mock.patch.object(daemon_mod, "ACTIVE_DIR", Path(tmp)), \
                mock.patch.object(daemon_mod, "ClientPool"), \
                mock.patch.object(daemon_mod, "stop_proc") as stop, \
                mock.patch.object(daemon_mod, "type_text") as paste, \
                mock.patch.object(daemon_mod, "transcribe_via_whisper") as fallback, \
                mock.patch.object(daemon_mod, "log"):
            daemon = daemon_mod.Daemon()
            session = daemon_mod.LiveSession(daemon._pool)
            session._wav_path.write_bytes(b"audio" * 100)
            recorder = session._recorder = mock.Mock()
            segment = mock.Mock()
            session._segments.append(segment)
            daemon._active = session
            self.assertEqual(daemon.handle_command("cancel"), "cancelled\n")
            self.assertEqual(daemon.handle_command("cancel"), "idle\n")
            stop.assert_called_once_with(recorder, "unknown")
            session._pump_and_finalize()
            self.assertFalse(session._wav_path.exists())
            cancelled = Path(tmp) / "assistant-desktop-dictation" / "cancelled"
            saved = cancelled / f"{session._wav_path.stem}-rambler.wav"
            self.assertEqual(saved.read_bytes(), b"audio" * 100)
            segment.close_input.assert_called_once()
            segment.wait_done.assert_not_called()
            paste.assert_not_called()
            fallback.assert_not_called()

    def test_cancelled_stream_skips_buffered_retry(self):
        seg = _make_stub_segment()
        seg._ogg_backup = [b"audio"]
        seg.pcm_bytes = 16000
        seg.max_rms = 1800
        seg._encoder_done.set()
        seg._cancelled.set()
        seg._stream_chunks_once = mock.Mock(return_value="")
        seg._run_s3_loop()
        self.assertFalse(seg.used_buffered_retry)
        seg._pool.reset.assert_not_called()
        self.assertTrue(seg._done.is_set())

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required for Opus encoding")
    def test_handoff_encodes_a_wav_and_finishes_a_buffered_rambler_request(self):
        class Client:
            def stream(self, method, url, headers, content):
                self.request = list(content)
                return _FakeResponse(trailers={"grpc-status": "0"})

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "recording-001.wav"
            with wave.open(str(source), "wb") as wav:
                wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
                wav.writeframes(bytes(32_000))
            client = Client()
            pool = mock.Mock()
            pool.get.return_value = client
            with mock.patch.object(daemon_mod.s3, "load_s3_headers", return_value={}):
                self.assertEqual(daemon_mod.transcribe_wav_file(source, pool), "")
            self.assertIn(b"OggS", b"".join(client.request[1:-1]))
            self.assertEqual(client.request[-1], daemon_mod.s3._grpc_frame(daemon_mod.s3.end_request()))

    def test_handoff_replays_every_wav_frame_across_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "recording-001.wav"
            pcm = bytes(range(200)) * 4  # 400 frames, with two 160-frame segments and a short tail.
            with wave.open(str(source), "wb") as wav:
                wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
                wav.writeframes(pcm)
            segments = []

            class Segment:
                def __init__(self, index, pool, *, buffered):
                    self.buffered = buffered
                    self.audio = bytearray()
                    self.error = None
                    self.text = f"part {index}"
                    segments.append(self)

                def write_pcm(self, chunk):
                    self.audio.extend(chunk)

                def close_input(self):
                    self.closed = True

                def wait_done(self):
                    return self.closed

            with (
                mock.patch.object(daemon_mod, "SEGMENT_HARD_S", 0.01),
                mock.patch.object(daemon_mod, "S3Segment", Segment),
            ):
                self.assertEqual(daemon_mod.transcribe_wav_file(source, mock.sentinel.pool), "part 0 part 1 part 2")
            self.assertEqual([len(segment.audio) for segment in segments], [320, 320, 160])
            self.assertEqual(b"".join(segment.audio for segment in segments), pcm)
            self.assertTrue(all(segment.buffered for segment in segments))

    def test_failed_handoff_keeps_the_audio_without_whisper_fallback_or_paste(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "recording-001.wav"
            source.write_bytes(b"complete audio")
            with (
                mock.patch.object(daemon_mod, "STATE_ROOT", root),
                mock.patch.object(daemon_mod, "FAILED_DIR", root / "failed"),
                mock.patch.object(daemon_mod, "LOG_PATH", root / "dictation.log"),
                mock.patch.object(daemon_mod, "ClientPool"),
                mock.patch.object(daemon_mod, "transcribe_wav_file", side_effect=RuntimeError("unavailable")),
                mock.patch.object(daemon_mod, "transcribe_via_whisper") as whisper,
                mock.patch.object(daemon_mod, "type_text") as paste,
            ):
                self.assertEqual(daemon_mod.transcribe_handoff(source), 1)
                whisper.assert_not_called()
                paste.assert_not_called()
            self.assertFalse(source.exists())
            self.assertEqual((root / "failed/recording-001-rambler.wav").read_bytes(), b"complete audio")

    def test_extract_grpc_status_prefers_trailers_and_handles_bytes(self):
        status, msg = daemon_mod.extract_grpc_status(
            headers={"content-type": "application/grpc"},
            trailers=[(b"grpc-status", b"4"), (b"grpc-message", b"DEADLINE_EXCEEDED")],
        )
        self.assertEqual(status, "4")
        self.assertEqual(msg, "DEADLINE_EXCEEDED")

    def test_nonzero_grpc_trailer_raises_instead_of_empty_speech(self):
        seg = _make_stub_segment()
        resp = _FakeResponse(
            status_code=200,
            trailers=[(b"grpc-status", b"13"), (b"grpc-message", b"INTERNAL")],
            raw_chunks=[],
        )
        client = _FakeClient(resp, consume_content=True)
        with self.assertRaisesRegex(RuntimeError, "gRPC status 13: INTERNAL"):
            seg._stream_chunks_once(client, iter([b"ogg1"]), mode="live")

    def test_premature_live_eof_before_end_request_raises(self):
        seg = _make_stub_segment()
        resp = _FakeResponse(status_code=200, raw_chunks=[])
        # Simulate server half-closing without consuming the generator through end_request()
        client = _FakeClient(resp, consume_content=False)
        with self.assertRaisesRegex(RuntimeError, "before end_of_data"):
            seg._stream_chunks_once(client, iter([b"ogg1"]), mode="live")

    def test_wait_done_sets_timeout_error_when_latch_expires(self):
        seg = _make_stub_segment()
        completed = seg.wait_done(timeout=0.01)
        self.assertFalse(completed)
        self.assertIsNotNone(seg.error)
        self.assertIn("timed out", seg.error)

    def test_empty_live_response_with_speech_retries_buffered(self):
        seg = _make_stub_segment()
        seg.pcm_bytes = 64000
        seg.max_rms = 1800.0
        seg._ogg_backup = [b"OggS-hdr", b"OggS-tags", b"OggS-audio"]
        seg._encoder_done.set()
        seg._pool.get.return_value = mock.MagicMock()
        seg._pool.reset.return_value = mock.MagicMock()

        calls = []

        def fake_stream(_client, _chunks, _sent_flag=None, mode="live"):
            calls.append(mode)
            return "" if mode == "live" else "recovered final sentence"

        seg._stream_chunks_once = fake_stream
        seg._run_s3_loop()

        self.assertEqual(calls, ["live", "buffered"])
        self.assertTrue(seg.used_buffered_retry)
        self.assertEqual(seg.text, "recovered final sentence")
        self.assertIsNone(seg.error)

    def test_cancelled_history_rotates_independently_and_ignores_empty_wavs(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
            root = Path(tmp)
            completed = root / "recording-000.wav"
            completed.write_bytes(b"completed" * 10)
            saved = daemon_mod.archive_recording(completed, "whisper")
            for i in range(21):
                wav = root / f"recording-{i:03}.wav"
                wav.write_bytes(bytes([i]) * 128)
                daemon_mod.archive_cancelled(wav, "whisper" if i % 2 else "rambler")
            empty = root / "recording-099.wav"
            empty.write_bytes(bytes(44))
            self.assertIsNone(daemon_mod.archive_cancelled(empty, "whisper"))
            self.assertFalse(empty.exists())
            cancelled = root / "assistant-desktop-dictation" / "cancelled"
            self.assertEqual(len(list(cancelled.glob("*.wav"))), 20)
            self.assertFalse((cancelled / "recording-000-rambler.wav").exists())
            self.assertTrue((cancelled / "recording-001-whisper.wav").exists())
            self.assertTrue(saved.exists())

    def test_rambler_and_whisper_share_a_bounded_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(root)}):
                session = object.__new__(daemon_mod.LiveSession)
                session._metadata = {}
                for i in range(21):
                    wav = root / f"recording-{i:03}.wav"
                    wav.write_bytes(bytes([i]) * 128)
                    if i % 2 == 0:
                        session._wav_path = wav
                        session._archive_wav()
                    else:
                        daemon_mod.archive_recording(wav, "whisper")
                    self.assertFalse(wav.exists())

            history = root / "assistant-desktop-dictation" / "history"
            self.assertEqual(len(list(history.glob("*.wav"))), 20)
            self.assertFalse((history / "recording-000-rambler.wav").exists())
            self.assertEqual((history / "recording-001-whisper.wav").read_bytes(), bytes([1]) * 128)
            self.assertEqual((history / "recording-020-rambler.wav").read_bytes(), bytes([20]) * 128)

    def test_s3_load_headers_from_env_file_and_missing_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "rambler.env"
            env_path.write_text(
                "# comment\n"
                "RAMBLER_S3_API_KEY='unit-test-key'\n"
                "RAMBLER_S3_ANDROID_CERT=UNITTESTCERT\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                headers = daemon_mod.s3.load_s3_headers(env_file=env_path)
                self.assertEqual(headers["x-goog-api-key"], "unit-test-key")
                self.assertEqual(headers["x-android-cert"], "UNITTESTCERT")
                self.assertEqual(
                    headers["x-android-package"],
                    "com.google.android.googlequicksearchbox",
                )

                with self.assertRaises(RuntimeError):
                    daemon_mod.s3.load_s3_headers(env_file=Path(tmp) / "missing.env")

            with mock.patch.dict(
                os.environ,
                {"RAMBLER_S3_API_KEY": "env-override-key"},
                clear=True,
            ):
                headers = daemon_mod.s3.load_s3_headers(env_file=env_path)
                self.assertEqual(headers["x-goog-api-key"], "env-override-key")
                self.assertEqual(headers["x-android-cert"], "UNITTESTCERT")


if __name__ == "__main__":
    unittest.main()
