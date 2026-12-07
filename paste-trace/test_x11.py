"""Exercise the X11 selection observer. Run via xvfb-run -a."""

import os
from pathlib import Path
import select
import subprocess
import sys


OWNER = """
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication
app = QApplication([])
app.clipboard().setText("dictation fixture")
QTimer.singleShot(250, lambda: print("ready", flush=True))
app.exec()
"""

READER = """
import sys
from PyQt6.QtWidgets import QApplication
app = QApplication([])
print(app.clipboard().text(), flush=True)
sys.stdin.read()
"""


def line(pipe):
    if not select.select([pipe], [], [], 5)[0]:
        raise TimeoutError("X11 process did not respond")
    return pipe.readline().strip()


def main():
    build = Path(sys.argv[1]).resolve()
    env = {**os.environ, "QT_QPA_PLATFORM": "xcb"}
    observer = subprocess.Popen(
        [str(build / "dictation-paste-trace-x11")], env=env, stdout=subprocess.PIPE, text=True
    )
    owner = subprocess.Popen([sys.executable, "-c", OWNER], env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert line(observer.stdout) == "ready"
        assert line(owner.stdout) == "ready"
        with subprocess.Popen(
            [sys.executable, "-c", READER], env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True,
        ) as reader:
            # Keep the reader connected until the observer has resolved the recorded XID.
            try:
                assert line(reader.stdout) == "dictation fixture"
                request = line(observer.stdout)
            finally:
                reader.stdin.close()
            _, client, requestor, pid, server_time = map(int, request.split())
            assert client and requestor and server_time and pid == reader.pid, request
            print(f"Observed a clipboard-text request from X11 client {client}, PID {pid}.")
    finally:
        for proc in (owner, observer):
            proc.terminate()
            proc.wait(timeout=3)


if __name__ == "__main__":
    main()
