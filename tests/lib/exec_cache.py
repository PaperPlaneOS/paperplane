"""Stand-in programs for host tests, written once and linked into each test's folder.

macOS checks a newly written executable at its first exec (0.1 s to over 1 s), but not a hard link to a file that has
run. install() keeps one read-only copy of each content in the system's temporary directory and hard-links it into
place, so the check is paid once per content. Being read-only, a copy cannot be changed by one test under the others;
to change one, install() it again."""
import hashlib
import os
import shutil
import tempfile

CACHE = os.path.join(tempfile.gettempdir(), f"pp-exec-cache-{os.getuid()}")


def install(path, text, mode=0o755):
    """Writes text (str or bytes) to path as an executable with mode, through the cache."""
    data = text.encode() if isinstance(text, str) else text
    mode &= 0o555  # read-only, as above
    key = hashlib.sha256(data + b"\0%o" % mode).hexdigest()
    src = os.path.join(CACHE, key)
    if not os.path.exists(src):
        os.makedirs(CACHE, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=CACHE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, src)  # atomic: another test process may be writing the same content
    if os.path.lexists(path):
        os.remove(path)
    try:
        os.link(src, path)
    except OSError:  # another filesystem: a copy, which pays the check
        shutil.copyfile(src, path)
        os.chmod(path, mode)
