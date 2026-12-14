# SPDX-License-Identifier: GPL-3.0-or-later
"""Writing a file and running a script in a test's running container, with nothing on docker exec's stdin.

`docker exec -i` with its input on stdin can miss the input's end: the command inside (cat, bash -s) then waits for
more until the caller's time limit (Docker Desktop on the Mac, under the suites' load: 5 of 1,800 such writes past
20 s, none of 1,200 with the text as an argument). Here the text or script goes as an argument and stdin is not
attached. One argument holds at most 128 KiB on Linux (MAX_ARG_STRLEN): longer text is refused here."""
import subprocess

ARG_MAX_TEXT = 120 * 1024


def _fits(text):
    if len(text.encode()) > ARG_MAX_TEXT:
        raise ValueError(f"container_exec: {len(text.encode())} bytes is more than one argument holds")


def put(container, shell, path, text="", append=False, timeout=60):
    """PATH in CONTAINER holds TEXT (str), or gets it at its end with append: written whole through PATH.new and a
    rename, so a reader in the container never sees it part-written. SHELL: the container's sh. Returns the
    CompletedProcess (stderr as text)."""
    _fits(text)
    script = ('mkdir -p "${1%/*}" && printf %s "$2" >>"$1"' if append else
              'mkdir -p "${1%/*}" && printf %s "$2" >"$1.new" && mv -f "$1.new" "$1"')
    return subprocess.run(["docker", "exec", container, shell, "-c", script, "sh", path, text],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def run_script(container, shell, script, timeout=300):
    """SCRIPT run by SHELL in CONTAINER (`SHELL -c SCRIPT`). Returns the CompletedProcess (text)."""
    _fits(script)
    return subprocess.run(["docker", "exec", container, shell, "-c", script], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout)
