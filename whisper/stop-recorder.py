"""Wait for a recorder started by an earlier invocation of the toggle."""

import errno
import os
import select
import signal
import sys
import time


def stop(pid: int, stop_at_ms: int = 0) -> int:
    if pid <= 1:
        return 1
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return 2
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return 0
    except OSError as exc:
        if exc.errno in (errno.ENOSYS, errno.EPERM):
            return 2
        raise
    try:
        exited = select.poll()
        exited.register(fd, select.POLLIN)
        remaining_ms = stop_at_ms - time.time_ns() // 1_000_000
        if remaining_ms > 0 and exited.poll(min(1000, remaining_ms)):
            return 0
        for sig in (signal.SIGINT, signal.SIGTERM):
            if sig == signal.SIGTERM:
                print(f"Recorder did not stop after 2 seconds; terminating pid={pid}", flush=True)
            try:
                signal.pidfd_send_signal(fd, sig)
            except ProcessLookupError:
                return 0
            if exited.poll(2000):
                return 0
        return 1
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(stop(int(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 0))
