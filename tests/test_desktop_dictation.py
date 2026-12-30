import importlib.util
import fcntl
import io
import json
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "whisper"
    / "transcribe-and-type.py"
)
SPEC = importlib.util.spec_from_file_location("transcribe_and_type", MODULE_PATH)
transcribe_and_type = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(transcribe_and_type)
import whisper_auth  # noqa: E402


class RetryCancelledTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.root), "XDG_RUNTIME_DIR": str(self.root),
            "WAYLAND_MODIFIER_STATE_FILE": str(self.root / "keys"),
        }))
        self.whisper = self.root / "assistant-desktop-dictation"
        self.rambler = self.root / "rambler-desktop-dictation"
        self.cancelled = self.whisper / "cancelled"
        self.cancelled.mkdir(parents=True)
        self.rambler.mkdir()
        self.latest = self.cancelled / "recording-002-rambler.wav"
        self.latest.write_bytes(b"B" * 100)
        (self.cancelled / "recording-001-whisper.wav").write_bytes(b"A" * 100)
        self.enterContext(patch.object(transcribe_and_type.sys, "argv", ["client", "--retry-cancelled"]))
        self.send = self.enterContext(patch.object(transcribe_and_type, "transcribe", return_value=("Hi", {}, -1)))
        self.paste = self.enterContext(patch.object(transcribe_and_type, "type_text", return_value=(65, True, "", None, "")))
        self.notice = self.enterContext(patch.object(transcribe_and_type, "notify_retry"))
        self.enterContext(patch.object(transcribe_and_type, "report_delivery"))
        self.enterContext(patch.object(transcribe_and_type, "log"))

    def test_retry_uses_newest_and_does_not_block_recorders_or_repeat(self):
        def send(audio, **kwargs):
            self.assertEqual(audio, self.latest)
            for root in (self.whisper, self.rambler):
                with (root / "toggle.lock").open("a") as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(transcribe_and_type.main(), 0)
            return "Hi", {}, -1

        self.send.side_effect = send
        (self.root / "keys").write_text("CTRL=1\n")
        with patch.object(transcribe_and_type.time, "sleep", side_effect=lambda _: (self.root / "keys").write_text("CTRL=0\n")) as wait:
            self.assertEqual(transcribe_and_type.main(), 0)
        wait.assert_called_once()
        self.send.assert_called_once()
        self.paste.assert_called_once_with("Hi")
        self.notice.assert_not_called()
        self.assertEqual(self.latest.read_bytes(), b"B" * 100)
        self.assertFalse((self.whisper / "queue").exists())

    def test_ignores_capture_and_busy_toggle_locks(self):
        marker = self.whisper / "current-audio-path"
        marker.write_text("active.wav")
        self.assertEqual(transcribe_and_type.main(), 0)
        self.assertEqual(marker.read_text(), "active.wav")
        marker.unlink()
        for root in (self.whisper, self.rambler):
            with (root / "toggle.lock").open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.assertEqual(transcribe_and_type.main(), 0)
        self.send.assert_not_called()
        self.paste.assert_not_called()
        self.notice.assert_not_called()

    def test_offline_retry_and_empty_history_notify_without_queueing(self):
        self.send.side_effect = ConnectionRefusedError()
        self.assertEqual(transcribe_and_type.main(), 1)
        self.assertIn("server", self.notice.call_args.args[0])
        self.assertTrue(self.latest.exists())
        for path in self.cancelled.glob("*.wav"):
            path.unlink()
        self.assertEqual(transcribe_and_type.main(), 0)
        self.assertIn("No cancelled", self.notice.call_args.args[0])
        self.send.assert_called_once()
        self.paste.assert_not_called()
        self.assertFalse((self.whisper / "queue").exists())


class DeliveryTimingFormatTests(unittest.TestCase):
    @patch.object(transcribe_and_type.time, "time", return_value=2.0)
    def test_breakdown_splits_paste_and_restore(self, _mock_time):
        self.assertEqual(
            transcribe_and_type.format_delivery_timing(
                {"client_stop_to_upload_ms": 45, "server_total_ms": 345},
                stop_requested_ms=1000,
                type_ms=605,
                paste_phases=(90, 512),
            ),
            "total_ms=1000 (client_stop_to_upload_ms=45 + "
            "client_network_and_delivery_overhead_ms=8 + server_total_ms=345 + "
            "client_paste_shortcut_sent_ms=90 + client_clipboard_restore_ms=512)",
        )

    def test_parses_helper_markers(self):
        self.assertEqual(
            transcribe_and_type.paste_phase_times(
                "paste_shortcut_sent=5.090000\nclipboard_restore_finished=5.602000\n",
                5.0,
                605,
            ),
            (90, 512),
        )
        self.assertIsNone(transcribe_and_type.paste_phase_times("", 5.0, 605))

    @patch.object(transcribe_and_type.time, "time", return_value=2.002)
    def test_total_breakdown_names_non_server_overhead(self, _mock_time):
        details = transcribe_and_type.format_delivery_timing(
            {
                "client_stop_to_upload_ms": 211,
                "client_stop_finalize_ms": 62,
                "client_queue_wait_ms": 149,
                "client_file_read_ms": 0,
                "server_total_ms": 693,
            },
            stop_requested_ms=1000,
            type_ms=81,
        )

        self.assertEqual(
            details,
            "total_ms=1002 (client_stop_to_upload_ms=211 + "
            "client_network_and_delivery_overhead_ms=17 + server_total_ms=693 + "
            "client_paste_ms=81)",
        )


class DesktopDeliveryReportTests(unittest.TestCase):
    def test_archived_transcript_is_private_and_keeps_original_and_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue"
            queue.mkdir()
            audio = queue / "recording-001.wav"
            audio.write_bytes(b"audio" * 20)
            audio.with_suffix(".json").write_text('{"recording_duration_ms": 1200}')
            response = dict(text="colour", original_text="color", model="large-v3",
                            backend="faster-whisper", decoding={"beam_size": 2},
                            timings={"server_transcribe_ms": 123})
            with (
                patch.object(transcribe_and_type, "open_whisper", return_value=io.BytesIO(json.dumps(response).encode())),
                patch.object(transcribe_and_type, "type_text", return_value=(65, True, "", None, "paste_target_class=editor")),
                patch.object(transcribe_and_type, "report_delivery"),
                patch.object(transcribe_and_type, "log"),
            ):
                outcome = transcribe_and_type.process_recording(audio)
                transcribe_and_type.settle_recording(audio, outcome, queue)
            sidecar = queue.parent / "history" / "recording-001-whisper.json"
            self.assertEqual(sidecar.stat().st_mode & 0o777, 0o600)
            info = json.loads(sidecar.read_text())
            for key in ("text", "original_text", "backend", "model", "decoding"):
                self.assertEqual(info[key], response[key])
            self.assertEqual(info["destination"], "editor")
            self.assertEqual(info["transcription_ms"], 123)
            self.assertEqual(info["recording_duration_ms"], 1200)

    def setUp(self):
        key = Path(self.enterContext(tempfile.TemporaryDirectory())) / "whisper.key"
        key.write_text("a" * 64 + "\n")
        self.enterContext(patch.object(whisper_auth, "KEY_PATH", key))

    def test_delivery_auth_uses_private_file_and_does_not_forward_on_redirect(self):
        with patch.object(whisper_auth._direct, "open", return_value=io.BytesIO()) as send:
            transcribe_and_type.report_delivery("complete", "total_ms=5")
        request = send.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer " + "a" * 64)
        self.assertNotIn("Authorization", request.headers)

    def test_custom_server_never_receives_desktop_key(self):
        request = whisper_auth.urllib.request.Request("http://example.com:5001/transcribe_raw")
        with patch.object(whisper_auth.urllib.request, "urlopen") as send:
            whisper_auth.open_whisper(request, timeout=1)
        send.assert_called_once()
        self.assertFalse(request.has_header("Authorization"))

    def test_retry_pads_upload_once_without_modifying_recording(self):
        pcm = b"\x23\x01\xff\x7f" * 8000
        with tempfile.TemporaryDirectory() as directory:
            audio_path = Path(directory) / "recording.wav"
            with wave.open(str(audio_path), "wb") as audio:
                audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                audio.writeframes(pcm)
            original = audio_path.read_bytes()
            for _ in range(2):
                response = io.BytesIO(b'{"text":"test"}')
                with (
                    patch.object(whisper_auth._direct, "open", return_value=response) as send,
                    patch.object(transcribe_and_type, "log"),
                ):
                    transcribe_and_type.transcribe(audio_path)
                with wave.open(io.BytesIO(send.call_args.args[0].data), "rb") as upload:
                    self.assertEqual(upload.getnframes(), 16000 + 4800)
                    self.assertEqual(upload.readframes(4800), bytes(9600))
                    self.assertEqual(upload.readframes(16000), pcm)
                self.assertEqual(audio_path.read_bytes(), original)

    def test_upload_declares_that_desktop_will_report_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            audio_path = Path(directory) / "fixture.wav"
            audio_path.write_bytes(b"audio")
            response = io.BytesIO(json.dumps({"text": "Test transcript."}).encode())
            with (
                patch.object(
                    whisper_auth._direct, "open", return_value=response
                ) as urlopen,
                patch.object(transcribe_and_type, "log") as log,
            ):
                text, _, _ = transcribe_and_type.transcribe(audio_path)
                self.assertNotIn("Test transcript.", str(log.call_args_list))

        request = urlopen.call_args.args[0]
        headers = {key.lower(): value for key, value in request.header_items()}
        self.assertEqual(headers["x-client-delivery-report"], "desktop")
        self.assertEqual(headers["authorization"], "Bearer " + "a" * 64)
        self.assertEqual(request.data, b"audio")
        self.assertEqual(text, "Test transcript.")

    def run_client(
        self,
        *,
        text="Test transcript.",
        paste_result=(65, True, "", None, ""),
        paste_error=None,
        transcription_error=None,
    ):
        with (
            patch.object(transcribe_and_type.sys, "argv", ["client", "fixture.wav"]),
            patch.object(
                transcribe_and_type, "transcribe", return_value=(text, {}, -1),
                side_effect=transcription_error,
            ),
            patch.object(
                transcribe_and_type, "type_text", return_value=paste_result,
                side_effect=paste_error,
            ) as type_text,
            patch.object(transcribe_and_type, "report_delivery") as report,
            patch.object(transcribe_and_type, "log"),
        ):
            exit_code = transcribe_and_type.main()
        return exit_code, type_text, report

    def test_successful_paste_reports_complete(self):
        exit_code, type_text, report = self.run_client()
        self.assertEqual(exit_code, 0)
        type_text.assert_called_once_with("Test transcript.")
        report.assert_called_once_with("complete", "total_ms=-1 client_paste_ms=65")

    def test_clipboard_paste_reports_target_and_shortcut(self):
        diagnostics = transcribe_and_type.paste_target_details(
            "paste_shortcut_sent=1.5\npaste_target_class=TelegramDesktop\n"
            "paste_clipboard_backend=copyq\npaste_shortcut=ctrl_v\nclipboard_restore_trigger=timeout\n"
        )
        exit_code, _, report = self.run_client(paste_result=(65, True, "", (24, 41), diagnostics))
        self.assertEqual(exit_code, 0)
        report.assert_called_once_with(
            "complete", "total_ms=-1 client_paste_shortcut_sent_ms=24 "
            "client_clipboard_restore_ms=41 paste_target_class=TelegramDesktop "
            "paste_clipboard_backend=copyq paste_shortcut=ctrl_v clipboard_restore_trigger=timeout",
        )

    def test_modifier_refusal_reports_refused(self):
        exit_code, _, report = self.run_client(
            paste_result=(12, False, "modifier_pressed_during_typing", None, ""),
        )
        self.assertEqual(exit_code, 3)
        report.assert_called_once_with(
            "refused", "total_ms=-1 client_paste_ms=12 "
            "refusal_reason=modifier_pressed_during_typing",
        )

    def test_paste_failure_reports_failed_and_preserves_retry_exit_code(self):
        exit_code, _, report = self.run_client(paste_error=RuntimeError("helper failed"))
        self.assertEqual(exit_code, 1)
        report.assert_called_once_with("failed", "error=helper failed")

    def test_transcription_failure_does_not_report_delivery(self):
        exit_code, type_text, report = self.run_client(
            transcription_error=RuntimeError("server unavailable"),
        )
        self.assertEqual(exit_code, 1)
        type_text.assert_not_called()
        report.assert_not_called()

    def test_empty_transcript_does_not_report_delivery(self):
        exit_code, type_text, report = self.run_client(text="")
        self.assertEqual(exit_code, 0)
        type_text.assert_not_called()
        report.assert_not_called()


if __name__ == "__main__":
    unittest.main()
