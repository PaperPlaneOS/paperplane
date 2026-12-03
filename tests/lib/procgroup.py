"""Ending a test's process group for good.

A harness starts a script under test in a session of its own and ends it with SIGKILL to the whole group. One
killpg is not enough: a child the script forks at that moment can miss the signal and live on in the group,
reparented to init (seen on macOS under load, with a shell that forks in a loop as boot.sh restarting a menu
does). So the group is killed again until no member is left."""
import os
import signal
import time


def end_group(pgid, limit_s=5.0):
    """SIGKILL to process group PGID until it has no member that can still run. True once it is empty (or holds only
    zombies: macOS answers EPERM then); False if members were still there after LIMIT_S."""
    end = time.monotonic() + limit_s
    while True:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
