# SPDX-License-Identifier: GPL-3.0-or-later
"""A PUT of N MiB to ppxferd with Digest, as fast as the socket takes it or at a set rate, for
host measurements. Standard library only.

    python3 -I bench_put.py IP USER PASS MIB [KIB_PER_S]

Prints: seconds, MiB/s, and the longest time one send() waited (the server not reading).
"""
import hashlib
import http.client
import os
import re
import socket
import sys
import time

IP, USER, PASSWORD, MIB = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
RATE = int(sys.argv[5]) * 1024 if len(sys.argv) > 5 else 0
PATH = f"/bench-{MIB}.bin"

c = http.client.HTTPConnection(IP, 80, timeout=120)
c.request("HEAD", "/")
r = c.getresponse()
r.read()
nonce = re.search(r'nonce="([0-9a-f]+)"', " ".join(r.headers.get_all("WWW-Authenticate"))).group(1)
h = lambda t: hashlib.md5(t.encode()).hexdigest()
cn = os.urandom(8).hex()
resp = h(f"{h(f'{USER}:PaperPlane:{PASSWORD}')}:{nonce}:00000001:{cn}:auth:{h('PUT:' + PATH)}")
auth = (f'Digest username="{USER}", realm="PaperPlane", nonce="{nonce}", uri="{PATH}", qop=auth, nc=00000001, '
        f'cnonce="{cn}", response="{resp}", algorithm=MD5')
s = socket.create_connection((IP, 80))
total = MIB << 20
s.sendall(f"PUT {PATH} HTTP/1.1\r\nHost: {IP}\r\nAuthorization: {auth}\r\nContent-Length: {total}\r\n\r\n".encode())
block = os.urandom(64 << 10)
t0 = time.monotonic()
sent, worst = 0, 0.0
while sent < total:
    if RATE:
        due = t0 + sent / RATE
        now = time.monotonic()
        if due > now:
            time.sleep(due - now)
    n = min(len(block), total - sent)
    a = time.monotonic()
    s.sendall(block[:n])
    worst = max(worst, time.monotonic() - a)
    sent += n
ans = s.recv(4096).split(b"\r\n")[0].decode()
secs = time.monotonic() - t0
print(f"{ans} {MIB} MiB in {secs:.2f} s = {MIB / secs:.1f} MiB/s; longest send wait {worst * 1000:.0f} ms")
