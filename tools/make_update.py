#!/usr/bin/env python3
"""Update files: a signed copy of an image's system for ppupdate (packages/ppupdate). Run with python3 -I.

  python3 -I tools/make_update.py keygen DIR [--name NAME]
        a new Ed25519 key: DIR/NAME.key (the 32-byte seed as hex, mode 0600) and DIR/NAME.pub (the public key as hex)
  python3 -I tools/make_update.py add-key --name NAME --role release|development --public HEX
        [--keys-json manifest/update-keys.json]
        a public key added to the listing (HEX: NAME.pub's text): after the other keys of its role, refused when the
        name or the key is listed already or HEX is not an Ed25519 public key. Only the public half is ever given:
        the private key stays where keygen wrote it
  python3 -I tools/make_update.py build --image IMG --manifest IMG.manifest.json --key KEYFILE [--out DIR]
        [--keys-json manifest/update-keys.json]
        the update file for the image's system: DIR/paperplane-<device>-<version>.update (default DIR: the image's)
  python3 -I tools/make_update.py verify FILE --keys KEYSFILE
        every check the device makes that needs no card: header, signature, trusted key (KEYSFILE: "HEX NAME" lines,
        as /etc/paperplane-update-keys, or update-keys.json), payload and system sizes and SHA-256, zstd window
  python3 -I tools/make_update.py index --key KEYFILE --out DIR --base URL [--files PREFIX]
        [--keys-json manifest/update-keys.json] FILE...
        the signed index of one version's update files (each verified, one per device): DIR/paperplane.index.
        URL: the folder the files are served from (a release's download folder); with --files, it must be PREFIX
        (the image's UPDATE_FILES, ending in "/") followed by one path segment, as the device requires
  python3 -I tools/make_update.py verify-index FILE --keys KEYSFILE [--files PREFIX]
        the index's form, trusted key and signature, as the device checks them; with --files, its base too

The file: a text header, at most 4096 bytes, then the payload (the system's ext4, zstd at ZSTD_LEVEL and
ZSTD_WINDOW_LOG, one frame with its content size and checksum):

  PPUPDATE 1
  format=1 / version / sequence / devices / chip / layout / loader / compression=zstd / payload_bytes /
  payload_sha256 / system_bytes / system_sha256 / build_id      (one key=value per line, in this order)
  sig=<public key hex> <signature hex>
  (an empty line)

The index (paperplane.index, at most 16384 bytes; the device fetches it from its channel's URL, UPDATE_STABLE or
UPDATE_BETA, and the same signed bytes serve both channels):

  PPINDEX 2
  format=2 / version / sequence / layout / loader      (one key=value per line, in this order)
  base=<URL of the folder holding the update files>    (http(s)://host[:port][/path], no trailing slash)
  file=<device> paperplane-<device>-<version>.update <bytes> <sha256>      (one per device, sorted by device)
  sig=<public key hex> <signature hex>
  (an empty line)

An update file's URL is base/<name>.

The Ed25519 signature (RFC 8032) covers every byte before the sig= line. The facts come from the image: the system is
SYSTEM-A's file system (P2_START, P2_FS_SECTORS of the manifest's layout), and device, chip, layout, loader
capabilities, version and sequence come from its /etc/paperplane-release, which must agree with the manifest's
release record (version, sequence, device, chip; image/release.py writes both); the build id from the manifest,
checked against the system's /etc/paperplane-build-id. The system must hold its own boot entry,
/boot/extlinux/extlinux.conf (an image whose boot files are on BOOT, a boot-sequence test image, is refused).

A key's role comes from manifest/update-keys.json: a release version (MAJOR.MINOR.PATCH, not 0.0.N) is signed only
with a release key, a development version (0.0.N) only with a development key; a key not listed there is refused. The
same rule holds for an index and for each update file it lists; any listed key of the role signs, so an index and its
files may carry different release keys. The same image and key give the same bytes (zstd and Ed25519 are
deterministic).

Host only, standard library only (Python 3.14's compression.zstd). The image and files read are data: nothing in
them is run.
"""
import argparse
import hashlib
import json
import os
import re
import struct
import sys
import tempfile

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEYS_JSON = os.path.join(ROOT, "manifest", "update-keys.json")

HEADER_MAX = 4096
MAGIC_LINE = b"PPUPDATE 1\n"
HEADER_KEYS = ("format", "version", "sequence", "devices", "chip", "layout", "loader", "compression",
               "payload_bytes", "payload_sha256", "system_bytes", "system_sha256", "build_id")
VALUE = re.compile(r"[!-~]{1,200}")
NAME_LIST = re.compile(r"[a-z0-9_-]+(,[a-z0-9_-]+)*")
NAME = re.compile(r"[a-z0-9_-]+")
# MAJOR.MINOR.PATCH, each 0-999 without a leading zero (image/release.py VERSION).
VERSION = re.compile(r"(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})")
RELEASE_SEQUENCE_MIN = 1000
HEX64 = re.compile(r"[0-9a-f]{64}")
# The zstd setting: level and window log (None: the level's own window, with no long-distance matching; a window log
# turns long-distance matching on). ppupdate's decoder takes a window of at most 2**DEVICE_WINDOW_LOG_MAX bytes
# (WINDOW_LOG_MAX in packages/ppupdate/ppupdate.c; tests/unit/test_make_update.py checks they agree): a frame whose
# window is larger is refused here.
ZSTD_LEVEL, ZSTD_WINDOW_LOG = 22, 26
DEVICE_WINDOW_LOG_MAX = 26
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
INDEX_NAME = "paperplane.index"
INDEX_MAX = 16384
INDEX_MAGIC = b"PPINDEX 2\n"
INDEX_FORMAT = "2"
INDEX_KEYS = ("format", "version", "sequence", "layout", "loader")
# A URL's form, as ppupdate's url_scheme and image/release.py's URL_FORM take it: http(s)://host[:port][/segment]...,
# a host of ASCII letters, digits, dots and hyphens starting and ending with a letter or digit, a port 1-65535 without
# a leading zero, segments of letters, digits and ._~- that are not "." or "..", no trailing slash; at most URL_MAX
# bytes.
URL_FORM = re.compile(r"(https?)://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::([1-9][0-9]{0,4}))?"
                      r"((?:/[A-Za-z0-9._~-]+)*)")
URL_MAX = 511
INDEX_FILE = re.compile(r"file=([a-z0-9_-]+) (\S+) ([1-9]\d{0,18}) ([0-9a-f]{64})")
SECTOR = 512
ALIGN = 4096
CHUNK = 4 << 20
SYSTEM_LABEL = "SYSTEM-A"
RELEASE_FILE = "/etc/paperplane-release"
BUILD_ID_FILE = "/etc/paperplane-build-id"
# The system's own boot entry: the loader starts the slot the boot control record names from this file (ppslot), so a
# system without it cannot start after an install. An image built with a boot-sequence test kit keeps its kernel and
# entries on BOOT instead, and its system is refused here.
BOOT_CONF = "/boot/extlinux/extlinux.conf"


class UpdateError(Exception):
    pass


# ------------------------------------------------------------------ versions ---

def version_sequence(version: str) -> int:
    """MAJOR.MINOR.PATCH -> MAJOR*1000000 + MINOR*1000 + PATCH. 0.0.N (N 1-999) is a development version, any other
    a release; 0.0.0 is no version."""
    m = VERSION.fullmatch(version or "")
    if not m:
        raise UpdateError(f"version {version!r} is not MAJOR.MINOR.PATCH")
    major, minor, patch = (int(g) for g in m.groups())
    sequence = major * 1000000 + minor * 1000 + patch
    if not sequence:
        raise UpdateError(f"version {version!r} is not a version (a development version is 0.0.N, N 1-999)")
    return sequence


def is_development(version: str) -> bool:
    return version_sequence(version) < RELEASE_SEQUENCE_MIN


# ------------------------------------------------------------------- Ed25519 ---
# RFC 8032 section 6 (the reference code), with SHA-512 from hashlib. Signing is not constant-time: it runs only on
# the signer's own machine, where no one can time it.

_P = 2 ** 255 - 19
_Q = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _sha512_modq(data: bytes) -> int:
    return int.from_bytes(hashlib.sha512(data).digest(), "little") % _Q


def _add(a, b):
    p = _P
    x = (a[1] - a[0]) * (b[1] - b[0]) % p
    y = (a[1] + a[0]) * (b[1] + b[0]) % p
    c = 2 * a[3] * b[3] * _D % p
    d = 2 * a[2] * b[2] % p
    e, f, g, h = y - x, d - c, d + c, y + x
    return (e * f % p, g * h % p, f * g % p, e * h % p)


def _mul(s: int, pt):
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _add(q, pt)
        pt = _add(pt, pt)
        s >>= 1
    return q


def _equal(a, b) -> bool:
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0


def _recover_x(y: int, sign: int):
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = 4 * pow(5, _P - 2, _P) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def _compress(pt) -> bytes:
    zinv = pow(pt[2], _P - 2, _P)
    x, y = pt[0] * zinv % _P, pt[1] * zinv % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decompress(s: bytes):
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


def _expand(seed: bytes):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def public_key(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise UpdateError("an Ed25519 seed is 32 bytes")
    return _compress(_mul(_expand(seed)[0], _G))


def sign(seed: bytes, message: bytes) -> bytes:
    a, prefix = _expand(seed)
    pub = _compress(_mul(a, _G))
    r = _sha512_modq(prefix + message)
    rs = _compress(_mul(r, _G))
    s = (r + _sha512_modq(rs + pub + message) * a) % _Q
    return rs + s.to_bytes(32, "little")


def verify_signature(pub: bytes, message: bytes, signature: bytes) -> bool:
    if len(signature) != 64:
        return False
    a = _decompress(pub)
    r = _decompress(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if a is None or r is None or s >= _Q:
        return False
    h = _sha512_modq(signature[:32] + pub + message)
    return _equal(_mul(s, _G), _add(r, _mul(h, a)))


# ---------------------------------------------------------------------- keys ---

def read_seed(path: str) -> bytes:
    with open(path) as fh:
        text = fh.read().strip()
    if not HEX64.fullmatch(text):
        raise UpdateError(f"{path}: not a 32-byte seed in hex")
    return bytes.fromhex(text)


def keygen(folder: str, name: str) -> tuple:
    if not NAME.fullmatch(name):
        raise UpdateError(f"key name {name!r}: use a-z, 0-9, - and _")
    os.makedirs(folder, exist_ok=True)
    key_path, pub_path = os.path.join(folder, name + ".key"), os.path.join(folder, name + ".pub")
    for p in (key_path, pub_path):
        if os.path.lexists(p):
            raise UpdateError(f"{p} exists: a key is never overwritten")
    seed = os.urandom(32)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(seed.hex() + "\n")
    with open(pub_path, "x") as fh:
        fh.write(public_key(seed).hex() + "\n")
    return key_path, pub_path


def key_roles(path: str) -> dict:
    """{public hex: (name, role)} from update-keys.json: a list of {name, role, public}, at the top or as "keys"."""
    with open(path) as fh:
        doc = json.load(fh)
    entries = doc.get("keys") if isinstance(doc, dict) else doc
    if not isinstance(entries, list):
        raise UpdateError(f"{path}: no list of keys")
    out = {}
    for e in entries:
        if not (isinstance(e, dict) and HEX64.fullmatch(str(e.get("public", ""))) and
                e.get("role") in ("release", "development") and isinstance(e.get("name"), str)):
            raise UpdateError(f"{path}: each key needs name, role (release or development) and public (hex)")
        if e["public"] in out:
            raise UpdateError(f"{path}: key {e['public'][:12]} listed twice")
        out[e["public"]] = (e["name"], e["role"])
    return out


def keys_json_text(doc: dict) -> str:
    """update-keys.json as the repository keeps it: format and comment, then one line per key."""
    lines = ["{", f'  "format": {json.dumps(doc["format"])},']
    if "comment" in doc:
        lines.append(f'  "comment": {json.dumps(doc["comment"], ensure_ascii=False)},')
    lines.append('  "keys": [')
    lines.append(",\n".join(f'    {{"name": {json.dumps(k["name"])}, "role": {json.dumps(k["role"])}, '
                             f'"public": {json.dumps(k["public"])}}}' for k in doc["keys"]))
    lines += ["  ]", "}"]
    return "\n".join(lines) + "\n"


def add_key(keys_json: str, name: str, role: str, public: str) -> dict:
    """The key added to keys_json after the last key of its role (or at the end); returns the new entry."""
    public = public.strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name):  # image/release.py KEY_NAME
        raise UpdateError(f"key name {name!r}: a-z or 0-9 first, then a-z, 0-9, - and _ (at most 32)")
    if role not in ("release", "development"):
        raise UpdateError(f"role {role!r}: release or development")
    if not HEX64.fullmatch(public) or _decompress(bytes.fromhex(public)) is None:
        raise UpdateError("the public key is not 64 lower-case hex digits of an Ed25519 public key")
    key_roles(keys_json)
    with open(keys_json) as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict) or set(doc) - {"format", "comment", "keys"} or "format" not in doc:
        raise UpdateError(f"{keys_json}: not an update-keys.json (format, comment, keys)")
    for k in doc["keys"]:
        if k["name"] == name or k["public"] == public:
            raise UpdateError(f"{keys_json}: {k['name']} is listed already (by name or by public key)")
    entry = {"name": name, "role": role, "public": public}
    same = [i for i, k in enumerate(doc["keys"]) if k["role"] == role]
    doc["keys"].insert(same[-1] + 1 if same else len(doc["keys"]), entry)
    write_atomic(keys_json, keys_json_text(doc).encode())
    return entry


def trusted_keys(path: str) -> dict:
    """{public bytes: name} from a device keys file ("HEX NAME" lines) or an update-keys.json."""
    with open(path) as fh:
        text = fh.read()
    if text.lstrip().startswith(("{", "[")):
        return {bytes.fromhex(k): v[0] for k, v in key_roles(path).items()}
    out = {}
    for line in text.splitlines():
        parts = line.split(None, 1)
        if parts and HEX64.fullmatch(parts[0]):
            out[bytes.fromhex(parts[0])] = parts[1].strip() if len(parts) > 1 else ""
    return out


# ---------------------------------------------------------------------- ext4 ---

class Ext4:
    """Reads regular files by path from an ext4 image held in memory: extents only, linear directories (the
    features PaperPlane's mke2fs uses: no dir_index, flex_bg, 64bit or inline data)."""

    def __init__(self, data):
        self.d = data
        sb = bytes(data[1024:2048])
        if len(sb) < 1024 or struct.unpack_from("<H", sb, 0x38)[0] != 0xEF53:
            raise UpdateError("the system is not an ext4 file system")
        self.blocks = struct.unpack_from("<I", sb, 0x04)[0]
        self.first_data = struct.unpack_from("<I", sb, 0x14)[0]
        self.bs = 1024 << struct.unpack_from("<I", sb, 0x18)[0]
        self.ipg = struct.unpack_from("<I", sb, 0x28)[0]
        self.inode_size = struct.unpack_from("<H", sb, 0x58)[0] or 128
        self.incompat = struct.unpack_from("<I", sb, 0x60)[0]
        self.ro_compat = struct.unpack_from("<I", sb, 0x64)[0]
        self.label = sb[0x78:0x88].rstrip(b"\0").decode("ascii", "replace")
        self.desc_size = struct.unpack_from("<H", sb, 0xFE)[0] if self.incompat & 0x80 else 32

    def _inode(self, n: int) -> bytes:
        group, index = divmod(n - 1, self.ipg)
        desc = (self.first_data + 1) * self.bs + group * self.desc_size
        table = struct.unpack_from("<I", self.d, desc + 8)[0]
        at = table * self.bs + index * self.inode_size
        return bytes(self.d[at:at + self.inode_size])

    def _extents(self, node: bytes, out: list) -> None:
        magic, entries, _, depth = struct.unpack_from("<HHHH", node, 0)
        if magic != 0xF30A:
            raise UpdateError("ext4: an extent header not valid")
        for i in range(entries):
            e = node[12 + 12 * i:24 + 12 * i]
            if depth:
                leaf = struct.unpack_from("<I", e, 4)[0] | struct.unpack_from("<H", e, 8)[0] << 32
                self._extents(bytes(self.d[leaf * self.bs:(leaf + 1) * self.bs]), out)
            else:
                lblock, length, hi, lo = struct.unpack_from("<IHHI", e, 0)
                unwritten = length > 32768
                out.append((lblock, length - 32768 if unwritten else length, hi << 32 | lo, unwritten))

    def _data(self, n: int) -> bytes:
        ino = self._inode(n)
        size = struct.unpack_from("<I", ino, 4)[0] | struct.unpack_from("<I", ino, 0x6C)[0] << 32
        if not struct.unpack_from("<I", ino, 0x20)[0] & 0x80000:
            raise UpdateError(f"ext4: inode {n} has no extents")
        extents = []
        self._extents(ino[0x28:0x28 + 60], extents)
        out = bytearray(size)
        for lblock, length, start, unwritten in extents:
            at = lblock * self.bs
            if unwritten or at >= size:
                continue
            chunk = bytes(self.d[start * self.bs:(start + length) * self.bs])
            out[at:at + len(chunk)] = chunk[:size - at]
        return bytes(out)

    def read(self, path: str):
        """The file's bytes, or None when the path does not exist."""
        n = 2
        for part in [p for p in path.split("/") if p]:
            mode = struct.unpack_from("<H", self._inode(n), 0)[0]
            if mode & 0xF000 != 0x4000:
                return None
            d, at, found = self._data(n), 0, None
            while at + 8 <= len(d):
                ino, rec, nlen = struct.unpack_from("<IHB", d, at)
                if rec < 8:
                    break
                if ino and d[at + 8:at + 8 + nlen] == part.encode():
                    found = ino
                    break
                at += rec
            if found is None:
                return None
            n = found
        if struct.unpack_from("<H", self._inode(n), 0)[0] & 0xF000 != 0x8000:
            return None
        return self._data(n)


def key_values(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep and re.fullmatch(r"[A-Z_][A-Z0-9_]*", k):
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            out[k] = v
    return out


# ----------------------------------------------------------------- the file ---

def header_text(fields: dict) -> bytes:
    lines = [MAGIC_LINE]
    for k in HEADER_KEYS:
        v = str(fields[k])
        if not VALUE.fullmatch(v):
            raise UpdateError(f"header value {k}={v!r} is not printable ASCII without spaces")
        lines.append(f"{k}={v}\n".encode())
    return b"".join(lines)


def parse_header(data: bytes) -> tuple:
    """(fields, signed bytes, public key, signature, header length) from a file's first bytes, as ppupdate reads
    them; UpdateError otherwise."""
    head = data[:HEADER_MAX]
    if not head.startswith(MAGIC_LINE):
        raise UpdateError("not an update file")
    at, fields = len(MAGIC_LINE), {}
    for k in HEADER_KEYS:
        end = head.find(b"\n", at)
        line = head[at:end].decode("ascii", "replace") if end >= 0 else ""
        key, sep, value = line.partition("=")
        if end < 0 or key != k or not sep or not VALUE.fullmatch(value):
            raise UpdateError(f"header line {k} missing, out of order or not valid")
        fields[k] = value
        at = end + 1
    signed = head[:at]
    m = re.match(rb"sig=([0-9a-f]{64}) ([0-9a-f]{128})\n\n", head[at:])
    if not m:
        raise UpdateError("no signature")
    return fields, signed, bytes.fromhex(m.group(1).decode()), bytes.fromhex(m.group(2).decode()), at + m.end()


def check_fields(f: dict) -> dict:
    """The header's values checked as the device checks them; numbers and hashes converted."""
    if f["format"] != "1" or f["compression"] != "zstd":
        raise UpdateError("format or compression not known")
    if not re.fullmatch(r"[1-9]\d{0,18}", f["sequence"]) or version_sequence(f["version"]) != int(f["sequence"]):
        raise UpdateError("sequence does not match the version")
    for k in ("devices", "loader"):
        if not NAME_LIST.fullmatch(f[k]):
            raise UpdateError(f"{k} is not a list of names")
    for k in ("chip", "layout"):
        if not NAME.fullmatch(f[k]):
            raise UpdateError(f"{k} is not a name")
    for k in ("payload_bytes", "system_bytes"):
        if not re.fullmatch(r"[1-9]\d{0,18}", f[k]):
            raise UpdateError(f"{k} is not a number")
    for k in ("payload_sha256", "system_sha256"):
        if not HEX64.fullmatch(f[k]):
            raise UpdateError(f"{k} is not a SHA-256")
    if int(f["system_bytes"]) % ALIGN:
        raise UpdateError(f"system_bytes is not a multiple of {ALIGN}")
    return f


def superblock_ok(system_start: bytes) -> None:
    """The system's superblock as ppupdate needs it: ext4, a label it can write without a checksum."""
    sb = system_start[1024:2048]
    if len(sb) < 1024 or struct.unpack_from("<H", sb, 0x38)[0] != 0xEF53:
        raise UpdateError("the system is not an ext4 file system")
    if struct.unpack_from("<I", sb, 0x64)[0] & 0x400:
        raise UpdateError("the system's ext4 has metadata checksums: its label cannot be written as is")


def image_facts(image: str, manifest: str) -> tuple:
    """(fields without payload values, system bytes) from the image and its manifest."""
    with open(manifest) as fh:
        man = json.load(fh)
    want = man.get("image_sha256")
    h = hashlib.sha256()
    with open(image, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    if want != h.hexdigest():
        raise UpdateError(f"{image}: SHA-256 is not the manifest's image_sha256")
    consts = man.get("layout", {}).get("partition_constants", {})
    start, sectors = consts.get("P2_START"), consts.get("P2_FS_SECTORS")
    if not (isinstance(start, int) and isinstance(sectors, int) and start > 0 and sectors > 0):
        raise UpdateError(f"{manifest}: layout.partition_constants has no P2_START and P2_FS_SECTORS")
    with open(image, "rb") as fh:
        mbr = fh.read(SECTOR)
        if mbr[510:512] != b"\x55\xaa" or struct.unpack_from("<I", mbr, 446 + 16 + 8)[0] != start:
            raise UpdateError(f"{image}: MBR entry 2 does not start at P2_START")
        fh.seek(start * SECTOR)
        system = fh.read(sectors * SECTOR)
    if len(system) != sectors * SECTOR:
        raise UpdateError(f"{image}: shorter than SYSTEM-A's file system")
    superblock_ok(system)
    fs = Ext4(memoryview(system))
    if fs.label != SYSTEM_LABEL:
        raise UpdateError(f"{image}: SYSTEM-A's label is {fs.label!r}")
    if fs.blocks * fs.bs != len(system):
        raise UpdateError(f"{image}: the ext4 is {fs.blocks * fs.bs} bytes, P2_FS_SECTORS says {len(system)}")
    build_id = man.get("build_id")
    on_root = fs.read(BUILD_ID_FILE)
    if not isinstance(build_id, str) or (on_root is not None and on_root.decode().strip() != build_id):
        raise UpdateError(f"{image}: build id {build_id!r} is not the system's {BUILD_ID_FILE}")
    release = fs.read(RELEASE_FILE)
    if release is None:
        raise UpdateError(f"{image}: the system has no {RELEASE_FILE}")
    kv = key_values(release.decode("utf-8", "replace"))
    missing = [k for k in ("VERSION", "SEQUENCE", "DEVICE", "CHIP", "LAYOUT", "LOADER") if not kv.get(k)]
    if missing:
        raise UpdateError(f"{RELEASE_FILE}: {', '.join(missing)} missing")
    version, device, chip, layout, loader = kv["VERSION"], kv["DEVICE"], kv["CHIP"], kv["LAYOUT"], kv["LOADER"]
    if str(version_sequence(version)) != kv["SEQUENCE"]:
        raise UpdateError(f"{RELEASE_FILE}: SEQUENCE {kv['SEQUENCE']} does not match VERSION {version}")
    if fs.read(BOOT_CONF) is None:
        raise UpdateError(f"{image}: SYSTEM-A has no {BOOT_CONF}, so the installed system could not start (the loader "
                          "boots a slot from its own /boot). A test kit with a boot sequence keeps its boot files on "
                          "BOOT: build the update from a plain image or one made with a kit with \"sequence\": false")
    rec = man.get("release")
    if not isinstance(rec, dict):
        raise UpdateError(f"{manifest}: no release record (version, sequence, device, chip)")
    for key, value in (("version", version), ("sequence", int(kv["SEQUENCE"])), ("device", device), ("chip", chip)):
        if rec.get(key) != value:
            raise UpdateError(f"{manifest}: release {key} {rec.get(key)!r} is not the system's {RELEASE_FILE} "
                              f"{value!r}")
    fields = {"format": 1, "version": version, "sequence": version_sequence(version), "devices": device,
              "chip": chip, "layout": layout, "loader": loader, "compression": "zstd", "build_id": build_id}
    return fields, system


def frame_window(frame: bytes) -> int:
    """The window a zstd frame needs its decoder to hold, in bytes (RFC 8878 3.1.1.1: the window descriptor, or the
    content size for a single-segment frame)."""
    if len(frame) < 6 or frame[:4] != ZSTD_MAGIC:
        raise UpdateError("not a zstd frame")
    fhd = frame[4]
    if not fhd & 0x20:
        exponent, mantissa = frame[5] >> 3, frame[5] & 7
        base = 1 << (10 + exponent)
        return base + base // 8 * mantissa
    at = 5 + (0, 1, 2, 4)[fhd & 3]
    size = (1, 2, 4, 8)[fhd >> 6]
    if len(frame) < at + size:
        raise UpdateError("zstd frame header cut short")
    return int.from_bytes(frame[at:at + size], "little") + (256 if size == 2 else 0)


def check_window(frame: bytes) -> None:
    window = frame_window(frame)
    if window > 1 << DEVICE_WINDOW_LOG_MAX:
        raise UpdateError(f"zstd window {window} bytes: ppupdate takes at most 2**{DEVICE_WINDOW_LOG_MAX}")


def compress(system) -> bytes:
    from compression import zstd
    p = zstd.CompressionParameter
    options = {p.compression_level: ZSTD_LEVEL, p.checksum_flag: 1, p.content_size_flag: 1}
    if ZSTD_WINDOW_LOG is not None:
        options.update({p.window_log: ZSTD_WINDOW_LOG, p.enable_long_distance_matching: 1})
    c = zstd.ZstdCompressor(options=options)
    c.set_pledged_input_size(len(system))
    out = [c.compress(system[i:i + CHUNK]) for i in range(0, len(system), CHUNK)]
    out.append(c.flush(zstd.ZstdCompressor.FLUSH_FRAME))
    frame = b"".join(out)
    check_window(frame)
    return frame


def check_role(version: str, role: str, name: str) -> None:
    """A development version is signed only with a development key, a release only with a release key."""
    if is_development(version) and role != "development":
        raise UpdateError(f"development version {version}: signed only with a development key ({name} is {role})")
    if not is_development(version) and role != "release":
        raise UpdateError(f"release version {version}: signed only with a release key ({name} is {role})")


def write_atomic(path: str, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".make_update-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def build(image: str, manifest: str, key: str, out_dir: str = None, keys_json: str = KEYS_JSON) -> str:
    seed = read_seed(key)
    pub = public_key(seed).hex()
    fields, system = image_facts(image, manifest)
    roles = key_roles(keys_json)
    if pub not in roles:
        raise UpdateError(f"{key}: public key {pub[:12]} is not in {keys_json}")
    check_role(fields["version"], roles[pub][1], roles[pub][0])
    out_dir = out_dir or os.path.dirname(os.path.abspath(image))
    if not os.path.isdir(out_dir):
        raise UpdateError(f"{out_dir}: no such folder")
    payload = compress(memoryview(system))
    fields.update(payload_bytes=len(payload), payload_sha256=hashlib.sha256(payload).hexdigest(),
                  system_bytes=len(system), system_sha256=hashlib.sha256(system).hexdigest())
    signed = header_text(fields)
    head = signed + f"sig={pub} {sign(seed, signed).hex()}\n\n".encode()
    if len(head) > HEADER_MAX:
        raise UpdateError(f"header is {len(head)} bytes, more than {HEADER_MAX}")
    out = os.path.join(out_dir, update_name(fields["devices"], fields["version"]))
    write_atomic(out, head + payload)
    return out


def update_name(device: str, version: str) -> str:
    return f"paperplane-{device}-{version}.update"


def verify(path: str, keys_file: str) -> dict:
    """Checks a file as the device does (except the card's facts); returns its header's fields."""
    from compression import zstd
    keys = trusted_keys(keys_file)
    with open(path, "rb") as fh:
        data = fh.read()
    fields, signed, pub, sig, head_len = parse_header(data)
    if pub not in keys:
        raise UpdateError(f"signed with key {pub.hex()[:12]}, not in {keys_file}")
    if not verify_signature(pub, signed, sig):
        raise UpdateError("signature not valid")
    check_fields(fields)
    payload = data[head_len:]
    if len(payload) != int(fields["payload_bytes"]):
        raise UpdateError("file size does not match its header")
    if hashlib.sha256(payload).hexdigest() != fields["payload_sha256"]:
        raise UpdateError("payload SHA-256 does not match the header")
    check_window(payload)
    d = zstd.ZstdDecompressor()
    system = d.decompress(payload, max_length=int(fields["system_bytes"]) + 1)
    if not d.eof or d.unused_data or len(system) != int(fields["system_bytes"]):
        raise UpdateError("payload is not one zstd frame of system_bytes")
    if hashlib.sha256(system).hexdigest() != fields["system_sha256"]:
        raise UpdateError("system SHA-256 does not match the header")
    superblock_ok(system[:4096])
    fields["key_name"] = keys[pub]
    fields["key_public"] = pub.hex()
    return fields


# ------------------------------------------------------------------ the index ---

def url_scheme(url) -> str:
    """"https" or "http" for a URL of URL_FORM, None for anything else."""
    m = URL_FORM.fullmatch(url) if isinstance(url, str) and len(url) <= URL_MAX else None
    if not m or (m.group(2) and int(m.group(2)) > 65535):
        return None
    if any(seg in (".", "..") for seg in m.group(3).split("/")[1:]):
        return None
    return m.group(1)


def check_base(base: str, files_prefix: str = None) -> None:
    """An index's base: a URL of URL_FORM; with files_prefix (the image's UPDATE_FILES: such a URL and one "/"),
    that prefix followed by one path segment, as ppupdate requires."""
    if url_scheme(base) is None:
        raise UpdateError(f"base {base!r} is not http(s)://host[:port][/path] (letters, digits and ._~- only, no "
                          "trailing slash)")
    if files_prefix is None:
        return
    if not files_prefix.endswith("/") or url_scheme(files_prefix[:-1]) is None:
        raise UpdateError(f"files prefix {files_prefix!r} is not http(s)://host[:port][/path]/")
    rest = base[len(files_prefix):]
    if not base.startswith(files_prefix) or not rest or "/" in rest:
        raise UpdateError(f"base {base} is not a folder of {files_prefix} (the prefix and one path segment)")


def index(key: str, out_dir: str, files: list, base: str, keys_json: str = KEYS_JSON,
          files_prefix: str = None) -> str:
    """The signed index of the update files (each verified against keys_json, one version, one device each and one
    file per device, named as the index names it), served from base (check_base, with files_prefix when given);
    written to out_dir/paperplane.index."""
    check_base(base, files_prefix)
    seed = read_seed(key)
    pub = public_key(seed).hex()
    roles = key_roles(keys_json)
    if pub not in roles:
        raise UpdateError(f"{key}: public key {pub[:12]} is not in {keys_json}")
    if not os.path.isdir(out_dir):
        raise UpdateError(f"{out_dir}: no such folder")
    if not files:
        raise UpdateError("an index lists at least one update file")
    entries, facts = {}, set()
    for path in files:
        try:
            f = verify(path, keys_json)
        except UpdateError as exc:
            raise UpdateError(f"{path}: {exc}") from None
        check_role(f["version"], roles[f["key_public"]][1], f["key_name"])
        device = f["devices"]
        if "," in device:
            raise UpdateError(f"{path}: for several devices ({device}); an index line names one")
        name = update_name(device, f["version"])
        if os.path.basename(path) != name:
            raise UpdateError(f"{path}: an index names this file {name}")
        if device in entries:
            raise UpdateError(f"{path}: a second file for {device}")
        facts.add((f["version"], f["sequence"], f["layout"], f["loader"]))
        h, size = hashlib.sha256(), 0
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(CHUNK), b""):
                h.update(block)
                size += len(block)
        entries[device] = (name, size, h.hexdigest())
    if len(facts) != 1:
        raise UpdateError("the files differ in version, layout or loader: an index lists one version")
    version, sequence, layout, loader = facts.pop()
    check_role(version, roles[pub][1], roles[pub][0])
    lines = [INDEX_MAGIC] + [f"{k}={v}\n".encode() for k, v in zip(INDEX_KEYS, (INDEX_FORMAT, version, sequence,
                                                                               layout, loader))]
    lines.append(f"base={base}\n".encode())
    lines += [f"file={d} {n} {b} {h}\n".encode() for d, (n, b, h) in sorted(entries.items())]
    signed = b"".join(lines)
    text = signed + f"sig={pub} {sign(seed, signed).hex()}\n\n".encode()
    if len(text) > INDEX_MAX:
        raise UpdateError(f"the index is {len(text)} bytes, more than {INDEX_MAX}")
    parse_index(text)
    out = os.path.join(out_dir, INDEX_NAME)
    write_atomic(out, text)
    return out


def parse_index(data: bytes) -> tuple:
    """(fields with base, [(device, name, bytes, sha256)], signed bytes, public key, signature) from an index, its
    form as ppupdate reads it; UpdateError otherwise."""
    if len(data) > INDEX_MAX or not data.startswith(INDEX_MAGIC):
        raise UpdateError("not an index")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise UpdateError("an index is ASCII text") from None
    lines = text.split("\n")
    fields = {}
    for i, k in enumerate(INDEX_KEYS, 1):
        key, sep, value = lines[i].partition("=") if i < len(lines) else ("", "", "")
        if key != k or not sep or not VALUE.fullmatch(value):
            raise UpdateError(f"index line {k} missing, out of order or not valid")
        fields[k] = value
    check_fields_index(fields)
    at = len(INDEX_KEYS) + 1
    key, sep, value = lines[at].partition("=") if at < len(lines) else ("", "", "")
    if key != "base" or not sep:
        raise UpdateError("index line base missing or out of order")
    check_base(value)
    fields["base"] = value
    files, at = [], at + 1
    while at < len(lines) and lines[at].startswith("file="):
        m = INDEX_FILE.fullmatch(lines[at])
        if not m:
            raise UpdateError(f"index line {at + 1} not valid")
        device, name, size, sha = m.groups()
        if name != update_name(device, fields["version"]):
            raise UpdateError(f"index line {at + 1}: the file is named {update_name(device, fields['version'])}")
        if files and files[-1][0] >= device:
            raise UpdateError(f"index line {at + 1}: devices not sorted or listed twice")
        files.append((device, name, int(size), sha))
        at += 1
    if not files:
        raise UpdateError("the index lists no file")
    m = re.fullmatch(r"sig=([0-9a-f]{64}) ([0-9a-f]{128})", lines[at]) if at < len(lines) else None
    if not m or lines[at + 1:] != ["", ""]:
        raise UpdateError("no signature, or text after it")
    signed = "\n".join(lines[:at]).encode() + b"\n"
    return fields, files, signed, bytes.fromhex(m.group(1)), bytes.fromhex(m.group(2))


def check_fields_index(f: dict) -> None:
    if f["format"] != INDEX_FORMAT:
        raise UpdateError("index format not known")
    if not re.fullmatch(r"[1-9]\d{0,18}", f["sequence"]) or version_sequence(f["version"]) != int(f["sequence"]):
        raise UpdateError("sequence does not match the version")
    if not NAME.fullmatch(f["layout"]) or not NAME_LIST.fullmatch(f["loader"]):
        raise UpdateError("layout or loader not valid")


def verify_index(path: str, keys_file: str, files_prefix: str = None) -> dict:
    """Checks an index as the device does: form, trusted key, signature, and with files_prefix (the image's
    UPDATE_FILES) its base. Returns its fields, files and key name."""
    keys = trusted_keys(keys_file)
    with open(path, "rb") as fh:
        data = fh.read(INDEX_MAX + 1)
    fields, files, signed, pub, sig = parse_index(data)
    if pub not in keys:
        raise UpdateError(f"signed with key {pub.hex()[:12]}, not in {keys_file}")
    if not verify_signature(pub, signed, sig):
        raise UpdateError("signature not valid")
    if files_prefix is not None:
        check_base(fields["base"], files_prefix)
    return dict(fields, files=files, key_name=keys[pub])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="make_update.py", description="Signed update files for ppupdate.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen")
    k.add_argument("dir")
    k.add_argument("--name", default="update")
    a = sub.add_parser("add-key")
    a.add_argument("--name", required=True)
    a.add_argument("--role", required=True, choices=("release", "development"))
    a.add_argument("--public", required=True)
    a.add_argument("--keys-json", default=KEYS_JSON)
    b = sub.add_parser("build")
    b.add_argument("--image", required=True)
    b.add_argument("--manifest", required=True)
    b.add_argument("--key", required=True)
    b.add_argument("--out")
    b.add_argument("--keys-json", default=KEYS_JSON)
    v = sub.add_parser("verify")
    v.add_argument("file")
    v.add_argument("--keys", required=True)
    i = sub.add_parser("index")
    i.add_argument("--key", required=True)
    i.add_argument("--out", required=True)
    i.add_argument("--base", required=True)
    i.add_argument("--files", dest="files_prefix")
    i.add_argument("--keys-json", default=KEYS_JSON)
    i.add_argument("files", nargs="+")
    vi = sub.add_parser("verify-index")
    vi.add_argument("file")
    vi.add_argument("--keys", required=True)
    vi.add_argument("--files", dest="files_prefix")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "keygen":
            key_path, pub_path = keygen(args.dir, args.name)
            with open(pub_path) as fh:
                print(f"key {key_path}\npublic {fh.read().strip()}")
        elif args.cmd == "add-key":
            entry = add_key(args.keys_json, args.name, args.role, args.public)
            print(f"added {entry['name']} ({entry['role']}) {entry['public']} to {args.keys_json}")
        elif args.cmd == "build":
            print(build(args.image, args.manifest, args.key, args.out, args.keys_json))
        elif args.cmd == "index":
            print(index(args.key, args.out, args.files, args.base, args.keys_json, args.files_prefix))
        elif args.cmd == "verify-index":
            f = verify_index(args.file, args.keys, args.files_prefix)
            print(f"ok version={f['version']} sequence={f['sequence']} layout={f['layout']} loader={f['loader']} "
                  f"base={f['base']} key={f['key_name']} devices={','.join(d for d, *_ in f['files'])}")
        else:
            f = verify(args.file, args.keys)
            print(f"ok version={f['version']} sequence={f['sequence']} devices={f['devices']} chip={f['chip']} "
                  f"key={f['key_name']} system_bytes={f['system_bytes']}")
    except (UpdateError, OSError, ValueError) as exc:
        print(f"make_update: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
