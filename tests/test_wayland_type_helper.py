import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


HELPER = Path(__file__).resolve().parents[1] / "wayland-type-helper.sh"
CLEAR_MODIFIERS = "META=0\nSHIFT=0\nCTRL=0\nALT=0\n"
HELD_MODIFIERS = "META=0\nSHIFT=0\nCTRL=1\nALT=0\n"

# This executable records requests only; it never connects to an input device.
FAKE_YDOTOOL = r"""
import json
import os
import sys
import time
from pathlib import Path

root = Path(os.environ['FAKE_ROOT'])
log = root / 'commands.jsonl'
args = sys.argv[1:]
text = sys.stdin.buffer.read().decode() if args[0] == 'type' else None
previous = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
phase = 1 + sum(item['args'][0] == 'type' for item in previous)
with log.open('a') as output:
    output.write(json.dumps({'args': args, 'text': text}) + '\n')
if args[0] == 'key' and '47:1' in args and os.environ.get('FAKE_TRANSFER_RECEIPT'):
    receipts = Path(os.environ['XDG_RUNTIME_DIR']) / 'assistant-desktop-dictation/paste-receipts'
    for marker in receipts.glob('*/armed'):
        marker.with_name('delivered').touch()
if (args[0] == 'key' and len(args) > 4 and os.environ.get('FAKE_MODIFIER_AFTER_RELEASE')) or (
    args[0] == 'type' and os.environ.get('FAKE_MODIFIER_DURING_PHASE') == str(phase)
):
    Path(os.environ['WAYLAND_MODIFIER_STATE_FILE']).write_text('META=0\nSHIFT=0\nCTRL=1\nALT=0\n')
    if args[0] == 'type':
        time.sleep(2)
if args[0] == 'type' and os.environ.get('FAKE_FAIL_PHASE') == str(phase):
    sys.exit(7)
"""

FAKE_COPYQ = r"""
import json
import os
import sys
from pathlib import Path

root = Path(os.environ['FAKE_ROOT'])
if os.environ.get('FAKE_COPYQ_FAIL'):
    sys.exit(1)
log = root / 'copyq.jsonl'
clip_path = root / 'clipboard.json'
args = sys.argv[1:]
script = args[1] if len(args) > 1 else ''
stdin_text = sys.stdin.buffer.read().decode()
prev_calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
with log.open('a') as output:
    output.write(json.dumps({'args': args, 'stdin': stdin_text}) + '\n')

def read_clip():
    if clip_path.exists():
        return json.loads(clip_path.read_text())
    return {'types': [], 'text': '', 'restored': False}

def write_clip(data):
    clip_path.write_text(json.dumps(data))

if 'application/x-assistant-dictation-transient' in script and 'getItem(0)' not in script:
    publish_num = 1 + sum(
        'application/x-assistant-dictation-transient' in c['args'][1] and 'getItem(0)' not in c['args'][1]
        for c in prev_calls
    )
    if os.environ.get('FAKE_MODIFIER_AFTER_COPY'):
        Path(os.environ['WAYLAND_MODIFIER_STATE_FILE']).write_text('META=0\nSHIFT=0\nCTRL=1\nALT=0\n')
    if os.environ.get('FAKE_COPYQ_STUCK_IMAGE'):
        write_clip({'types': ['image/png'], 'text': '', 'pending_polls': 0, 'restored': False})
    elif os.environ.get('FAKE_COPYQ_RACE_FIRST') and publish_num == 1:
        write_clip({'types': ['image/png'], 'text': '', 'pending_polls': 0, 'restored': False})
    else:
        delay_polls = int(os.environ.get('FAKE_COPYQ_DELAY_POLLS', '0'))
        write_clip({
            'types': ['image/png'] if delay_polls > 0 else [
                'text/plain;charset=utf-8', 'text/plain', 'UTF8_STRING',
                'application/x-assistant-dictation-transient',
            ],
            'ready_types': [
                'text/plain;charset=utf-8', 'text/plain', 'UTF8_STRING',
                'application/x-assistant-dictation-transient',
            ],
            'text': stdin_text,
            'pending_polls': delay_polls,
            'restored': False,
        })
elif 'getItem(0)' in script:
    cur = read_clip()
    if 'hasClipboardFormat' in script and 'application/x-assistant-dictation-transient' not in cur.get('types', []):
        sys.exit(0)
    write_clip({'types': ['image/png'], 'text': '', 'pending_polls': 0, 'restored': True})
"""

FAKE_KDOTOOL = r"""
import os
import sys

print(os.environ.get('FAKE_ACTIVE_CLASS', 'google-chrome'))
"""

FAKE_WL_COPY = r"""
import json
import os
import sys
from pathlib import Path

root = Path(os.environ['FAKE_ROOT'])
if os.environ.get('FAKE_WL_COPY_FAIL'):
    sys.exit(1)
log = root / 'wl_copy.jsonl'
clip_path = root / 'clipboard.json'
args = sys.argv[1:]
stdin_text = None if '--clear' in args else sys.stdin.buffer.read().decode()
with log.open('a') as output:
    output.write(json.dumps({'args': args, 'stdin': stdin_text}) + '\n')
if '--clear' in args:
    clip_path.write_text(json.dumps({'types': [], 'text': '', 'pending_polls': 0}))
else:
    clip_path.write_text(json.dumps({'types': ['text/plain'], 'text': stdin_text, 'pending_polls': 0}))
"""

FAKE_WL_PASTE = r"""
import json
import os
import sys
from pathlib import Path

root = Path(os.environ['FAKE_ROOT'])
clip_path = root / 'clipboard.json'
args = sys.argv[1:]

if clip_path.exists():
    clip = json.loads(clip_path.read_text())
else:
    saved = os.environ.get('FAKE_WL_PASTE_TEXT')
    if saved is not None:
        clip = {'types': ['text/plain'], 'text': saved, 'pending_polls': 0}
    else:
        clip = {'types': [], 'text': '', 'pending_polls': 0}

if '--list-types' in args:
    if os.environ.get('FAKE_MODIFIER_DURING_POLL'):
        Path(os.environ['WAYLAND_MODIFIER_STATE_FILE']).write_text('META=0\nSHIFT=0\nCTRL=1\nALT=0\n')
    pending = clip.get('pending_polls', 0)
    if pending > 0:
        clip['pending_polls'] = pending - 1
        if clip['pending_polls'] == 0 and clip.get('ready_types'):
            clip['types'] = clip['ready_types']
        clip_path.write_text(json.dumps(clip))
    if not clip.get('types'):
        sys.exit(1)
    if os.environ.get('FAKE_COPYQ_HANDOFF'):
        print('application/x-copyq-owner')
    sys.stdout.write('\n'.join(clip['types']) + '\n')
    sys.exit(0)

if not clip.get('types'):
    sys.exit(1)
req_type = None
if '--type' in args:
    idx = args.index('--type')
    if idx + 1 < len(args):
        req_type = args[idx + 1]
if os.environ.get('FAKE_COPYQ_HANDOFF'):
    with (root / 'reads.log').open('a') as log:
        if req_type == 'application/x-copyq-owner':
            if not clip.get('handoff'):
                print('copyq <Server-123>/4')
                log.write('server\n')
                clip['handoff'] = True
                clip_path.write_text(json.dumps(clip))
            else:
                print('copyq <cmd/provideClipboard-456>/1')
                log.write('provider\n')
            sys.exit(0)
        log.write('text\n')
if req_type and req_type not in clip.get('types', []):
    sys.exit(1)
sys.stdout.write(clip.get('text', ''))
"""


def _write_exec(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o755)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("flock"), "Linux flock required")
class WaylandPasteHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="assistant-paste-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state = self.root / "modifiers.env"
        self.state.write_text(CLEAR_MODIFIERS)
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "XDG_RUNTIME_DIR": str(self.root),
            "YDOTOOL_SOCKET": str(self.root / "unused-socket"),
            "WAYLAND_MODIFIER_STATE_FILE": str(self.state),
            "FAKE_ROOT": str(self.root),
            "ASSISTANT_PASTE_SETTLE_S": "0",
            "ASSISTANT_PASTE_RESTORE_DELAY_S": "0",
            "ASSISTANT_PASTE_READY_TIMEOUT_MS": "250",
            "ASSISTANT_PASTE_READY_RETRY_MS": "80",
            "ASSISTANT_PASTE_READY_POLL_S": "0.01",
        }
        for name in (
            "ASSISTANT_INSERT_MODE",
            "FAKE_MODIFIER_AFTER_RELEASE",
            "FAKE_MODIFIER_AFTER_COPY",
            "FAKE_MODIFIER_DURING_POLL",
            "FAKE_COPYQ_FAIL",
            "FAKE_COPYQ_STUCK_IMAGE",
            "FAKE_COPYQ_RACE_FIRST",
            "FAKE_COPYQ_DELAY_POLLS",
            "FAKE_COPYQ_HANDOFF",
            "FAKE_WL_COPY_FAIL",
            "FAKE_WL_PASTE_TEXT",
            "FAKE_ACTIVE_CLASS",
            "FAKE_TRANSFER_RECEIPT",
        ):
            self.env.pop(name, None)

        _write_exec(self.bin / "ydotool", FAKE_YDOTOOL)
        _write_exec(self.bin / "copyq", FAKE_COPYQ)
        _write_exec(self.bin / "kdotool", FAKE_KDOTOOL)
        _write_exec(self.bin / "wl-copy", FAKE_WL_COPY)
        _write_exec(self.bin / "wl-paste", FAKE_WL_PASTE)
        service = self.bin / "systemctl"
        service.write_text("#!/bin/sh\necho 'unexpected service access' >&2\nexit 99\n")
        service.chmod(0o755)

    def run_helper(self, text):
        return subprocess.run(
            ["bash", str(HELPER)],
            input=text,
            text=True,
            capture_output=True,
            env=self.env,
            timeout=5,
        )

    def commands(self):
        path = self.root / "commands.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def copyq_calls(self):
        path = self.root / "copyq.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def wl_copy_calls(self):
        path = self.root / "wl_copy.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_default_paste_uses_copyq_transient_mime_ctrl_v_and_restores(self):
        text = "Café — “hello” 🚀\nsecond line"
        for window_class in ("google-chrome", "xfce4-terminal"):
            with self.subTest(window_class=window_class):
                for name in ("commands.jsonl", "copyq.jsonl"):
                    (self.root / name).unlink(missing_ok=True)
                self.env["FAKE_ACTIVE_CLASS"] = window_class
                result = self.run_helper(text)
                self.assertEqual(result.returncode, 0, result.stderr)

                calls = self.copyq_calls()
                self.assertEqual(len(calls), 2)
                self.assertIn("application/x-assistant-dictation-transient", calls[0]["args"][1])
                self.assertEqual(calls[0]["stdin"], text)
                self.assertIn("getItem(0)", calls[1]["args"][1])

                keys = [c["args"] for c in self.commands() if c["args"][0] == "key"]
                self.assertIn(["key", "--key-delay", "0", "29:1", "47:1", "47:0", "29:0"], keys)

    def test_waits_for_copyq_provider_even_when_server_text_already_matches(self):
        self.env.update(FAKE_COPYQ_HANDOFF="1", ASSISTANT_PASTE_READY_RETRY_MS="1000",
                        ASSISTANT_PASTE_READY_TIMEOUT_MS="1000")
        result = self.run_helper("Already readable during handoff")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "reads.log").read_text().splitlines(),
                         ["server", "provider", "text"])
        self.assertEqual(len(self.copyq_calls()), 2)  # One publish and one restore.
        self.assertEqual(sum("47:1" in c["args"] for c in self.commands()), 1)

    def test_shift_ctrl_v_terminals_receive_ctrl_shift_v(self):
        self.env["FAKE_ACTIVE_CLASS"] = "kitty"
        result = self.run_helper("Hello terminal")
        self.assertEqual(result.returncode, 0, result.stderr)
        keys = [c["args"] for c in self.commands() if c["args"][0] == "key"]
        self.assertIn(["key", "--key-delay", "0", "29:1", "42:1", "47:1", "47:0", "42:0", "29:0"], keys)

    def test_paste_reports_shortcut_before_restore_delay(self):
        self.env["ASSISTANT_PASTE_TIMING"] = "1"
        self.env["ASSISTANT_PASTE_TRACE"] = "1"
        self.env["ASSISTANT_PASTE_RESTORE_DELAY_S"] = "0.05"
        self.env["FAKE_ACTIVE_CLASS"] = "TelegramDesktop"
        result = self.run_helper("Dictated text")
        self.assertEqual(result.returncode, 0, result.stderr)
        times = dict(line.split("=", 1) for line in result.stdout.splitlines())
        self.assertEqual(times["paste_target_class"], "TelegramDesktop")
        self.assertEqual(times["paste_clipboard_backend"], "copyq")
        self.assertEqual(times["paste_shortcut"], "ctrl_v")
        self.assertEqual(times["clipboard_restore_trigger"], "timeout")
        self.assertIn(
            "application/x-assistant-dictation-trace-" + times["paste_trace_id"],
            self.copyq_calls()[0]["args"][1],
        )
        self.assertGreaterEqual(float(times["clipboard_restore_begin"]), float(times["paste_shortcut_sent"]))
        self.assertGreaterEqual(
            float(times["clipboard_restore_finished"]) - float(times["paste_shortcut_sent"]),
            0.05,
        )

    def test_confirmed_transfer_restores_before_fixed_timeout(self):
        self.env.update(
            ASSISTANT_PASTE_TIMING="1", ASSISTANT_PASTE_TRACE="1",
            ASSISTANT_PASTE_RESTORE_DELAY_S="0.6", FAKE_TRANSFER_RECEIPT="1",
        )
        result = self.run_helper("Dictated text")
        self.assertEqual(result.returncode, 0, result.stderr)
        markers = dict(line.split("=", 1) for line in result.stdout.splitlines())
        self.assertEqual(markers["clipboard_restore_trigger"], "transfer-complete")
        self.assertLess(float(markers["clipboard_restore_begin"]) - float(markers["paste_shortcut_sent"]), 0.6)
        self.assertTrue(json.loads((self.root / "clipboard.json").read_text())["restored"])

    def test_large_text_passes_via_stdin_without_arg_limit(self):
        text = "Keep every character.\n" * 10000
        result = self.run_helper(text)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.copyq_calls()[0]["stdin"], text)

    def test_modifier_pressed_after_copy_aborts_paste_and_still_restores_clipboard(self):
        self.env["FAKE_MODIFIER_AFTER_COPY"] = "1"
        result = self.run_helper("Do not paste")
        self.assertEqual(result.returncode, 5, result.stderr)
        # Transient copy + guaranteed EXIT trap restore
        calls = self.copyq_calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("getItem(0)", calls[1]["args"][1])
        # Never sent Ctrl+V
        keys = [c["args"] for c in self.commands() if c["args"][0] == "key"]
        self.assertNotIn(["key", "--key-delay", "0", "29:1", "47:1", "47:0", "29:0"], keys)

    def test_wl_copy_fallback_saves_and_restores_previous_clipboard(self):
        self.env["FAKE_COPYQ_FAIL"] = "1"
        self.env["FAKE_WL_PASTE_TEXT"] = "previous clipboard content"
        result = self.run_helper("Dictated text")
        self.assertEqual(result.returncode, 0, result.stderr)
        wl_calls = self.wl_copy_calls()
        self.assertEqual(len(wl_calls), 2)
        self.assertEqual(wl_calls[0]["stdin"], "Dictated text")
        self.assertEqual(wl_calls[1]["stdin"], "previous clipboard content")

    def test_wl_copy_fallback_clears_when_clipboard_was_empty(self):
        self.env["FAKE_COPYQ_FAIL"] = "1"
        result = self.run_helper("Dictated text")
        self.assertEqual(result.returncode, 0, result.stderr)
        wl_calls = self.wl_copy_calls()
        self.assertEqual(len(wl_calls), 2)
        self.assertEqual(wl_calls[0]["stdin"], "Dictated text")
        self.assertIn("--clear", wl_calls[1]["args"])

    def test_falls_back_to_ydotool_type_when_no_clipboard_tool_works(self):
        self.env["FAKE_COPYQ_FAIL"] = "1"
        self.env["FAKE_WL_COPY_FAIL"] = "1"
        result = self.run_helper("Fallback text")
        self.assertEqual(result.returncode, 0, result.stderr)
        typed = [c["text"] for c in self.commands() if c["args"][0] == "type"]
        self.assertEqual("".join(typed), "Fallback text")

    def test_waits_for_delayed_copyq_provider_before_sending_ctrl_v(self):
        self.env["FAKE_COPYQ_DELAY_POLLS"] = "3"
        result = self.run_helper("Delayed transient text")
        self.assertEqual(result.returncode, 0, result.stderr)
        keys = [c["args"] for c in self.commands() if c["args"][0] == "key"]
        self.assertIn(["key", "--key-delay", "0", "29:1", "47:1", "47:0", "29:0"], keys)
        clip = json.loads((self.root / "clipboard.json").read_text())
        self.assertTrue(clip["restored"])
        self.assertEqual(clip["types"], ["image/png"])

    def test_retries_copyq_publish_when_first_offer_is_overwritten_by_stale_image(self):
        self.env["FAKE_COPYQ_RACE_FIRST"] = "1"
        result = self.run_helper("Retried dictation text")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.copyq_calls()
        publish_calls = [
            c for c in calls
            if "application/x-assistant-dictation-transient" in c["args"][1] and "getItem(0)" not in c["args"][1]
        ]
        self.assertEqual(len(publish_calls), 2)
        keys = [c["args"] for c in self.commands() if c["args"][0] == "key"]
        self.assertIn(["key", "--key-delay", "0", "29:1", "47:1", "47:0", "29:0"], keys)

    def test_refuses_ctrl_v_and_falls_back_to_typing_when_clipboard_stays_image(self):
        self.env["FAKE_COPYQ_STUCK_IMAGE"] = "1"
        result = self.run_helper("Never paste stale image")
        self.assertEqual(result.returncode, 0, result.stderr)
        keys = [c["args"] for c in self.commands() if c["args"][0] == "key"]
        self.assertNotIn(["key", "--key-delay", "0", "29:1", "47:1", "47:0", "29:0"], keys)
        self.assertEqual(self.wl_copy_calls(), [], "must not clobber clipboard image via wl-copy")
        typed = [c["text"] for c in self.commands() if c["args"][0] == "type"]
        self.assertEqual("".join(typed), "Never paste stale image")
        self.assertIn("not verified after CopyQ publish", result.stderr)

    def test_modifier_pressed_while_waiting_for_clipboard_aborts_without_pasting(self):
        self.env["FAKE_COPYQ_DELAY_POLLS"] = "5"
        self.env["FAKE_MODIFIER_DURING_POLL"] = "1"
        result = self.run_helper("Abort on modifier")
        self.assertEqual(result.returncode, 5, result.stderr)
        keys = [c["args"] for c in self.commands() if c["args"][0] == "key"]
        self.assertNotIn(["key", "--key-delay", "0", "29:1", "47:1", "47:0", "29:0"], keys)

    def test_restore_preserves_new_user_copy_made_during_paste_window(self):
        self.env["ASSISTANT_PASTE_RESTORE_DELAY_S"] = "0.15"
        proc = subprocess.Popen(
            ["bash", str(HELPER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self.env,
        )
        assert proc.stdin is not None
        proc.stdin.write("Transient dictation")
        proc.stdin.close()
        # Wait until Ctrl+V has been sent, then simulate the user copying new text
        # before the restore delay expires.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            keys = [c["args"] for c in self.commands() if c["args"][0] == "key"]
            if ["key", "--key-delay", "0", "29:1", "47:1", "47:0", "29:0"] in keys:
                (self.root / "clipboard.json").write_text(
                    json.dumps({"types": ["text/plain"], "text": "fresh manual copy", "restored": False})
                )
                break
            time.sleep(0.01)
        _, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, stderr)
        clip = json.loads((self.root / "clipboard.json").read_text())
        self.assertFalse(clip["restored"])
        self.assertEqual(clip["text"], "fresh manual copy")


@unittest.skipUnless(sys.platform == "linux" and shutil.which("flock"), "Linux flock required")
class WaylandTypeHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="assistant-type-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state = self.root / "modifiers.env"
        self.state.write_text(CLEAR_MODIFIERS)
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "XDG_RUNTIME_DIR": str(self.root),
            "YDOTOOL_SOCKET": str(self.root / "unused-socket"),
            "WAYLAND_MODIFIER_STATE_FILE": str(self.state),
            "FAKE_ROOT": str(self.root),
            "ASSISTANT_INSERT_MODE": "type",
        }
        for name in ("FAKE_MODIFIER_AFTER_RELEASE", "FAKE_MODIFIER_DURING_PHASE", "FAKE_FAIL_PHASE"):
            self.env.pop(name, None)
        _write_exec(self.bin / "ydotool", FAKE_YDOTOOL)
        service = self.bin / "systemctl"
        service.write_text("#!/bin/sh\necho 'unexpected service access' >&2\nexit 99\n")
        service.chmod(0o755)

    def run_helper(self, text):
        return subprocess.run(
            ["bash", str(HELPER)],
            input=text,
            text=True,
            capture_output=True,
            env=self.env,
            timeout=5,
        )

    def commands(self):
        path = self.root / "commands.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def typed(self):
        return [item for item in self.commands() if item["args"][0] == "type"]

    def test_paced_lead_in_and_fast_body_preserve_exact_text(self):
        text = "Hello, 'world'!\n--file=literal \\path\n\n"
        result = self.run_helper(text)
        self.assertEqual(result.returncode, 0, result.stderr)
        chunks = self.typed()
        self.assertEqual([item["text"] for item in chunks], [text[:3], text[3:]])
        self.assertEqual(chunks[0]["args"], ["type", "--key-delay", "20", "--key-hold", "10", "--file=-"])
        self.assertEqual(chunks[1]["args"], ["type", "--key-delay", "0", "--key-hold", "0", "--file=-"])

    def test_short_text_has_no_empty_second_phase_or_extra_characters(self):
        for text in ("H", "Hi", "Hey", "\n\n", "  "):
            with self.subTest(text=text):
                log = self.root / "commands.jsonl"
                log.unlink(missing_ok=True)
                result = self.run_helper(text)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([item["text"] for item in self.typed()], [text])

    def test_large_text_does_not_hit_command_argument_limit(self):
        text = "Keep every character.\n" * 10000
        result = self.run_helper(text)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual("".join(item["text"] for item in self.typed()), text)

    def test_empty_text_does_not_touch_keyboard(self):
        result = self.run_helper("")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), [])

    def test_held_modifier_refuses_all_typing(self):
        self.state.write_text(HELD_MODIFIERS)
        result = self.run_helper("Hello world")
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn("modifier key is currently held", result.stderr)
        self.assertEqual(self.typed(), [])

    def test_modifier_pressed_during_settling_is_rechecked(self):
        self.env["FAKE_MODIFIER_AFTER_RELEASE"] = "1"
        result = self.run_helper("Hello world")
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertEqual(self.typed(), [])

    def test_modifier_interrupts_both_typing_phases(self):
        for phase in (1, 2):
            with self.subTest(phase=phase):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                self.state.write_text(CLEAR_MODIFIERS)
                self.env["FAKE_MODIFIER_DURING_PHASE"] = str(phase)
                result = self.run_helper("Hello world")
                self.assertEqual(result.returncode, 5, result.stderr)
                self.assertIn("modifier key was pressed during typing", result.stderr)
                self.assertEqual(len(self.typed()), phase)

    def test_failed_lead_in_does_not_type_remainder(self):
        self.env["FAKE_FAIL_PHASE"] = "1"
        result = self.run_helper("Hello world")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(len(self.typed()), 1)


@unittest.skipUnless(
    sys.platform == "linux" and shutil.which("ydotool") and shutil.which("flock"),
    "Linux ydotool required",
)
class PrivateKeyboardSocketTests(unittest.TestCase):
    def test_real_ydotool_preserves_opening_letters_and_phase_boundary(self):
        # A private socket sinks all events: no daemon or desktop input is used.
        with tempfile.TemporaryDirectory(prefix="assistant-key-sink-") as directory:
            root = Path(directory)
            state = root / "modifiers.env"
            state.write_text(CLEAR_MODIFIERS)
            env = {
                **os.environ,
                "XDG_RUNTIME_DIR": str(root),
                "YDOTOOL_SOCKET": str(root / "sink"),
                "WAYLAND_MODIFIER_STATE_FILE": str(state),
                "ASSISTANT_INSERT_MODE": "type",
            }
            events = []
            event_format = struct.Struct("@llHHi")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sink:
                sink.bind(env["YDOTOOL_SOCKET"])
                sink.settimeout(0.02)
                proc = subprocess.Popen(
                    ["bash", str(HELPER)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                )
                try:
                    proc.stdin.write(b"Hello world.\n")
                    proc.stdin.close()
                    proc.stdin = None
                    deadline = time.monotonic() + 5
                    while True:
                        try:
                            events.extend(event_format.iter_unpack(sink.recv(65536)))
                        except socket.timeout:
                            if proc.poll() is not None:
                                break
                        if time.monotonic() >= deadline:
                            self.fail("typing helper did not finish")
                    _, stderr = proc.communicate(timeout=1)
                    self.assertEqual(proc.returncode, 0, stderr.decode())
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.communicate(timeout=2)
            down = [code for _, _, kind, code, value in events if kind == 1 and value == 1]
            self.assertEqual(down, [42, 35, 18, 38, 38, 24, 57, 17, 24, 19, 38, 32, 52, 28])
            for code in set(down):
                presses = sum(kind == 1 and key == code and value == 1 for _, _, kind, key, value in events)
                releases = sum(kind == 1 and key == code and value == 0 for _, _, kind, key, value in events)
                self.assertGreaterEqual(releases, presses)


if __name__ == "__main__":
    unittest.main()
