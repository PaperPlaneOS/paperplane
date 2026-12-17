#!/usr/bin/env python3
"""A small HTTP server for update files, to test ppupdate's online check and download on a local network.
Run with python3 -I.

  python3 -I tools/serve_updates.py DIR [--bind 0.0.0.0] [--port 8080] [--rate BYTES_PER_S]

Serves the regular files in DIR and in its folders, by path: GET and HEAD, no listing, no hidden files or folders,
no links, nothing outside DIR. One byte range per request (bytes=A-B, bytes=A-,
bytes=-N) gets 206 with Content-Range; a range that cannot be met gets 416. --rate throttles each response, so a
download can be cut midway (Wi-Fi off) and resumed. One log line per request on stderr.

The layout a test image built with --update-url URL reads (image/release.py), as GitHub and the website serve a
release's:
  DIR/paperplane.index    the Stable channel's index (UPDATE_STABLE=URL/paperplane.index)
  DIR/beta.index          the Beta channel's index (UPDATE_BETA=URL/beta.index)
  DIR/<folder>/           one build's update files, its index's base= URL/<folder> (UPDATE_FILES=URL/)
The two channel indexes are copies of a build's paperplane.index (make_update.py index --base URL/<folder>).

On start it prints the URL(s) to give a test image (the builder's --update-url): the bind address, or with 0.0.0.0
this Mac's addresses on en0 and en1 when it has them. Plain HTTP: only a development version (0.0.N) accepts it.
Standard library only; it reads DIR and writes nothing.
"""
import argparse
import http.server
import os
import re
import shutil
import socket
import subprocess
import sys
import time

sys.dont_write_bytecode = True
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
RANGE = re.compile(r"bytes=(\d*)-(\d*)")
BLOCK = 64 << 10


def parse_range(header: str, size: int):
    """(start, end) inclusive for a single-range header, None when there is no usable Range header (the whole file),
    or "unsatisfiable" (416). Several ranges or a malformed header are ignored, as RFC 9110 14.2 allows."""
    m = RANGE.fullmatch(header.strip()) if header else None
    if not m or (not m.group(1) and not m.group(2)):
        return None
    first, last = m.group(1), m.group(2)
    if not first:  # the last N bytes
        n = int(last)
        if n == 0 or size == 0:
            return "unsatisfiable"
        return max(0, size - n), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if last and end < start:
        return None
    if start >= size:
        return "unsatisfiable"
    return start, min(end, size - 1)


class Handler(http.server.BaseHTTPRequestHandler):
    """Serves server.folder's files; server.rate (bytes per second, 0: no limit) throttles each response."""
    protocol_version = "HTTP/1.1"
    server_version = "serve_updates"
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    def log_error(self, fmt, *args):
        pass  # an error response is logged once, as its request line

    def version_string(self):
        return self.server_version

    def file_of(self):
        """The served file's path, or None (404): /NAME, /FOLDER/NAME and so on, each part a plain name (no query,
        no hidden name), no link on the way."""
        parts = self.path.split("?", 1)[0].split("/")
        if parts[0] or len(parts) < 2 or not all(NAME.fullmatch(p) for p in parts[1:]):
            return None
        path = self.server.folder
        for part in parts[1:]:
            path = os.path.join(path, part)
            if os.path.islink(path):
                return None
        if not os.path.isfile(path):
            return None
        return path

    def do_HEAD(self):
        self.respond(body=False)

    def do_GET(self):
        self.respond(body=True)

    def respond(self, body: bool):
        path = self.file_of()
        if not path:
            self.send_error(404)
            return
        size = os.path.getsize(path)
        rng = parse_range(self.headers.get("Range"), size)
        if rng == "unsatisfiable":
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = rng if rng else (0, size - 1)
        length = end - start + 1 if size else 0
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if body and length:
            with open(path, "rb") as fh:
                fh.seek(start)
                try:
                    self.send_body(fh, length)
                except (BrokenPipeError, ConnectionResetError):
                    self.log_message("%s", "the client closed the connection")
                    self.close_connection = True

    def send_body(self, fh, length: int):
        """Sends length bytes from fh; with a rate, in blocks of a tenth of a second's bytes, each one sent when the
        bytes before it have taken their time."""
        rate = self.server.rate
        began, sent = time.monotonic(), 0
        while sent < length:
            if rate:
                wait = sent / rate - (time.monotonic() - began)
                if wait > 0:
                    time.sleep(wait)
            block = fh.read(min(BLOCK, length - sent, max(1, rate // 10) if rate else BLOCK))
            if not block:
                break
            self.wfile.write(block)
            sent += len(block)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, folder: str, bind: str, port: int, rate: int = 0, handler=Handler):
        self.folder = os.path.abspath(folder)
        self.rate = rate
        super().__init__((bind, port), handler)


def addresses(bind: str) -> list:
    if bind not in ("0.0.0.0", ""):
        return [bind]
    found = []
    tool = shutil.which("ipconfig")
    for iface in ("en0", "en1"):
        if not tool:
            break
        try:
            p = subprocess.run([tool, "getifaddr", iface], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        if p.returncode == 0 and p.stdout.strip():
            found.append(p.stdout.strip())
    return found or [socket.gethostname()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="serve_updates.py", description="Serves update files over HTTP for tests.")
    ap.add_argument("dir")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--rate", type=int, default=0, help="bytes per second for each response (0: no limit)")
    args = ap.parse_args(argv)
    if not os.path.isdir(args.dir):
        print(f"serve_updates: {args.dir} is not a folder", file=sys.stderr)
        return 1
    if args.rate < 0:
        print("serve_updates: --rate must be 0 or more", file=sys.stderr)
        return 1
    server = Server(args.dir, args.bind, args.port, args.rate)
    port = server.server_address[1]
    print(f"serving {server.folder} on port {port}" + (f", {args.rate} bytes/s" if args.rate else ""))
    for host in addresses(args.bind):
        print(f"update URL: http://{host}:{port}")
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
