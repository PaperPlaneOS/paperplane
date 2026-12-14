#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tests/behaviour/test_xfer.py class Browser.

A local proxy for a browser test: forwards 127.0.0.1:LPORT to 127.0.0.1:UPORT and rewrites Host, Origin and
Destination to the device's address. Requests with Content-Length bodies only. --no-preemptive sends Authorization
only after a 401 for the same method and path, as Safari on an iPhone does; --no-cookie strips the Cookie header.

    proxy.py LPORT UPORT DEVICE_IP [--no-preemptive] [--no-cookie]
"""
import socket
import sys
import threading

LPORT, UPORT, IP = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
NO_PREEMPTIVE = "--no-preemptive" in sys.argv[4:]
NO_COOKIE = "--no-cookie" in sys.argv[4:]
LOCAL = f"127.0.0.1:{LPORT}"
challenged = set()  # (method, path) whose last answer was a 401: the next one may log in
lock = threading.Lock()


def pipe(src, dst, last=None):
    try:
        while True:
            b = src.recv(65536)
            if not b:
                break
            if last is not None and b"HTTP/1.1 401 " in b and last:
                with lock:
                    challenged.add(last[-1])
            dst.sendall(b)
    except OSError:
        pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def client(c):
    u = socket.create_connection(("127.0.0.1", UPORT))
    last = []  # this connection's requests, (method, path)
    answers = threading.Thread(target=pipe, args=(u, c, last), daemon=True)
    answers.start()
    buf = b""
    try:
        while True:
            while b"\r\n\r\n" not in buf:
                k = c.recv(65536)
                if not k:
                    u.shutdown(socket.SHUT_WR)
                    return
                buf += k
            head, _, buf = buf.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            out, length = [lines[0]], 0
            key = tuple(lines[0].split()[:2])
            last.append(key)
            with lock:
                may_log_in = not NO_PREEMPTIVE or key in challenged
                challenged.discard(key)
            for l in lines[1:]:
                k, _, v = l.partition(":")
                v = v.strip()
                lk = k.lower()
                if lk == "host":
                    v = IP
                elif lk in ("origin", "destination", "referer"):
                    v = v.replace(f"http://{LOCAL}", f"http://{IP}")
                elif lk == "content-length":
                    length = int(v)
                elif lk == "cookie" and NO_COOKIE:
                    continue
                elif lk == "authorization":
                    if not may_log_in:
                        print("stripped", lines[0].split()[0], flush=True)
                        continue
                    print("auth", v.split()[0], lines[0].split()[0], flush=True)
                out.append(f"{k}: {v}")
            u.sendall(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
            while length:
                if not buf:
                    buf = c.recv(min(65536, length))
                    if not buf:
                        return
                n = min(len(buf), length)
                u.sendall(buf[:n])
                buf = buf[n:]
                length -= n
    except OSError:
        # The device closed while the browser was still sending: a refused request's body still coming when the
        # server's drain time ended. Once its answer is passed on, the browser's connection is closed, which resets
        # it as a direct connection would; left open and no longer read, the browser's send would wait forever.
        answers.join(10)
        c.close()


s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", LPORT))
s.listen(16)
print("ready", flush=True)
while True:
    c, _ = s.accept()
    threading.Thread(target=client, args=(c,), daemon=True).start()
