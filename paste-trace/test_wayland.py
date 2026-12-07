"""Exercise the real KWin clipboard path in an isolated nested session.

Run via dbus-run-session with the plugin build directory; pass --shortcut to
exercise Ctrl+V inside the private compositor. No live desktop input or
clipboard is used.
"""

import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time


OWNER = """
from PyQt6.QtCore import QMimeData, QTimer
from PyQt6.QtWidgets import QApplication, QWidget
app = QApplication([])
w = QWidget()
w.show()
def offer(tagged):
    data = QMimeData()
    data.setText("dictation fixture" if tagged else "replacement fixture")
    if tagged:
        data.setData("application/x-assistant-dictation-trace-" + sys.argv[1], b"1")
    app.clipboard().setMimeData(data)
import sys
QTimer.singleShot(500, lambda: offer(True))
QTimer.singleShot(2500, lambda: offer(False))
QTimer.singleShot(7500, app.quit)
app.exec()
"""

READER = """
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QWidget
app = QApplication([])
w = QWidget()
w.show()
def read():
    print(app.clipboard().text(), flush=True)
QTimer.singleShot(450, read)
QTimer.singleShot(2150, read)
QTimer.singleShot(3000, app.quit)
app.exec()
"""

KEY_READER = """
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QApplication, QWidget
app = QApplication([])
class Receiver(QWidget):
    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_V and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            print(app.clipboard().text(), flush=True)
            QTimer.singleShot(200, app.quit)
w = Receiver()
w.show()
w.setFocus()
QTimer.singleShot(250, lambda: print("ready", flush=True))
QTimer.singleShot(2500, app.quit)
app.exec()
"""


def read_line(pipe):
    if not select.select([pipe], [], [], 5)[0]:
        raise TimeoutError("Receiver timed out")
    return pipe.readline().strip()


def exercise_shortcut(env, build, paste_id):
    receipts = Path(env["XDG_RUNTIME_DIR"]) / "assistant-desktop-dictation/paste-receipts" / paste_id
    receipts.mkdir(parents=True, mode=0o700)
    (receipts / "armed").touch()
    with subprocess.Popen([sys.executable, "-c", KEY_READER], env=env, text=True, stdout=subprocess.PIPE) as reader:
        assert read_line(reader.stdout) == "ready"
        socket = Path(env["XDG_RUNTIME_DIR"]) / env["WAYLAND_DISPLAY"]
        subprocess.run([build / "test-send-paste", socket], env=env, check=True, timeout=2)
        assert read_line(reader.stdout) == "dictation fixture"
        for _ in range(50):
            if (receipts / "delivered").is_file():
                break
            time.sleep(0.01)
        else:
            raise AssertionError("The native Ctrl+V transferred text but did not acknowledge its pipe")


def main():
    build = Path(sys.argv[1]).resolve()
    paste_id = "d153d3a8-1402-4a52-966d-74bb672542a3"
    with tempfile.TemporaryDirectory(prefix="dictation-kwin-test-") as tmp:
        root = Path(tmp)
        env = {
            **os.environ,
            "XDG_RUNTIME_DIR": tmp,
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state"),
            "WAYLAND_DISPLAY": "paste-trace-test",
            "QT_PLUGIN_PATH": str(build / "plugins"),
            "QT_QPA_PLATFORM": "wayland",
            "QT_WAYLAND_RECONNECT": "0",
        }
        for key in ("DISPLAY", "XAUTHORITY", "WAYLAND_SOCKET"):
            env.pop(key, None)
        kwin_env = {key: value for key, value in env.items() if key not in ("WAYLAND_DISPLAY", "QT_QPA_PLATFORM")}
        shortcut = "--shortcut" in sys.argv[2:]
        log_path = root / "kwin.log"
        with log_path.open("w") as log:
            kwin = subprocess.Popen(
                ["kwin_wayland", "--virtual", "--no-lockscreen", "--socket", env["WAYLAND_DISPLAY"]],
                env=kwin_env, stdout=log, stderr=log,
            )
            owner = None
            try:
                for _ in range(40):
                    effects = subprocess.run(
                        ["qdbus6", "org.kde.KWin", "/Effects", "org.kde.kwin.Effects.listOfEffects"],
                        env=env, capture_output=True, text=True,
                    )
                    if "dictation-paste-trace" in effects.stdout:
                        break
                    time.sleep(0.1)
                else:
                    raise AssertionError(f"KWin did not discover plugin:\n{log_path.read_text()}")
                load = subprocess.check_output(
                    ["qdbus6", "org.kde.KWin", "/Effects", "org.kde.kwin.Effects.loadEffect", "dictation-paste-trace"],
                    env=env, text=True,
                ).strip()
                assert load == "true", log_path.read_text()
                state = root / "assistant-desktop-dictation"
                assert (state / "paste-receipts.available").is_file()
                (state / "paste-trace.enabled").touch()
                owner = subprocess.Popen([sys.executable, "-c", OWNER, paste_id], env=env, stderr=log)
                time.sleep(1.25)
                probe = subprocess.check_output(
                    ["wl-paste", "--type", "text/plain", "--no-newline"], env=env, text=True, timeout=2
                )
                assert probe == "dictation fixture", probe
                if shortcut:
                    exercise_shortcut(env, build, paste_id)
                else:
                    reader = subprocess.check_output([sys.executable, "-c", READER], env=env, text=True, timeout=7)
                journal = subprocess.check_output(
                    ["journalctl", "--user", f"_PID={kwin.pid}", "-o", "cat", "--no-pager"],
                    text=True,
                )
                lines = [line for line in (journal + log_path.read_text()).splitlines() if f"paste_id={paste_id}" in line]
                if shortcut:
                    assert any("event=clipboard_transfer_closed" in line for line in lines), lines
                    print("\n".join(lines))
                    return
                assert reader.splitlines() == ["dictation fixture", "replacement fixture"], (reader, lines)
                assert any(
                    "event=clipboard_request transport=wayland-data-control offer=dictation" in line
                    and "process=wl-paste" in line for line in lines
                ), lines
                for offer in ("dictation", "replacement"):
                    assert any(f"event=clipboard_selected offer={offer}" in line for line in lines), lines
                    assert any(f"event=clipboard_request transport=wayland offer={offer}" in line for line in lines), lines
                print("\n".join(lines))
            finally:
                if owner and owner.poll() is None:
                    owner.terminate()
                    owner.wait(timeout=3)
                kwin.terminate()
                kwin.wait(timeout=5)


if __name__ == "__main__":
    main()
