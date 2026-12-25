"""FAT32 volumes with directory entries no driver would write, and a reader of raw directory entries."""

import struct

RESERVED, CLUSTERS, SECTOR = 32, 70000, 512
FAT_SECTORS = (CLUSTERS + 2) * 4 // SECTOR + 1
DATA = (RESERVED + 2 * FAT_SECTORS) * SECTOR
END = 0x0FFFFFFF
DATE = 45 << 9 | 1 << 5 | 1


def checksum(short: bytes) -> int:
    total = 0
    for b in short:
        total = ((total & 1) << 7) + (total >> 1) + b & 0xFF
    return total


def entry(short: bytes, attr: int, start: int, size: int) -> bytes:
    return struct.pack("<11sBBBHHHHHHHI", short, attr, 0, 0, 0, DATE, DATE, start >> 16, 0, DATE, start & 0xFFFF, size)


def slots(short: bytes, name: str) -> bytes:
    units = name.encode("utf-16-le")
    if len(units) % 26:
        units += b"\0\0"
        units += b"\xff" * (-len(units) % 26)
    parts = [units[i:i + 26] for i in range(0, len(units), 26)]
    out = b""
    for n in range(len(parts), 0, -1):
        p = parts[n - 1]
        out += struct.pack("<B10sBBB12sH4s", n | (0x40 if n == len(parts) else 0), p[:10], 0x0F, 0, checksum(short), p[10:22], 0, p[22:])
    return out


def volume(path: str, tree: list, dirty=True) -> None:
    """tree: (short name of 11 bytes, long name or None, content as bytes or a list for a folder) entries. Clusters are
    one sector, and a folder's clusters lie apart, with its files' data between them."""
    fat = {0: 0x0FFFFFF8, 1: END}
    used = [2]
    data = {}

    def take() -> int:
        used[0] += 1
        return used[0] - 1

    def folder(items, start, parent, head=b""):
        size = len(head) + sum(32 + (len(slots(s, name)) if name else 0) for s, name, _ in items)
        chain, starts = [start], []
        for i, (_short, _name, content) in enumerate(items):
            starts.append(take())
            if isinstance(content, bytes):
                fat[starts[-1]] = END
                data[starts[-1]] = content
            if len(chain) * SECTOR < size:
                chain.append(take())
        while len(chain) * SECTOR < size:
            chain.append(take())
        for a, b in zip(chain, chain[1:] + [END]):
            fat[a] = b
        raw = head
        for (short, name, content), at in zip(items, starts):
            is_file = isinstance(content, bytes)
            raw += (slots(short, name) if name else b"") + entry(short, 0x20 if is_file else 0x10, at, len(content) if is_file else 0)
        for i, c in enumerate(chain):
            data[c] = raw[i * SECTOR:(i + 1) * SECTOR]
        for (_short, _name, content), at in zip(items, starts):
            if not isinstance(content, bytes):
                folder(content, at, start, entry(b".          ", 0x10, at, 0) + entry(b"..         ", 0x10, 0 if start == 2 else start, 0))

    folder(tree, take(), 0, entry(b"GAMES      ", 8, 0, 0))
    boot = bytearray(SECTOR)
    boot[:11] = b"\xEB\x58\x90mkfs.fat"
    struct.pack_into("<HBHBHHBHHHIIIHHIHH", boot, 11, SECTOR, 1, RESERVED, 2, 0, 0, 0xF8, 0, 32, 64, 0,
                     DATA // SECTOR + CLUSTERS, FAT_SECTORS, 0, 0, 2, 1, 6)
    boot[64:90] = struct.pack("<BBBI11s8s", 0x80, dirty, 0x29, 0x5050ABCD, b"GAMES      ", b"FAT32   ")
    boot[510:] = b"\x55\xAA"
    spare = bytes(boot[:65]) + b"\0" + bytes(boot[66:])
    info = bytearray(SECTOR)
    info[:4] = b"RRaA"
    struct.pack_into("<4sII", info, 484, b"rrAa", CLUSTERS - used[0] + 2, used[0])
    info[508:] = b"\0\0\x55\xAA"
    table = b"".join(struct.pack("<I", fat.get(c, 0)) for c in range(used[0]))
    with open(path, "wb") as fh:
        fh.truncate(DATA + CLUSTERS * SECTOR)
        for at, what in ((0, boot), (1, info), (6, spare), (7, info), (RESERVED, table), (RESERVED + FAT_SECTORS, table)):
            fh.seek(at * SECTOR)
            fh.write(what)
        for c, what in data.items():
            fh.seek(DATA + (c - 2) * SECTOR)
            fh.write(what)


def read(path: str) -> dict:
    """{folder: [(short name, long name or None)]} of a volume made here; ValueError for a long name whose slots don't
    fit its short name."""
    with open(path, "rb") as fh:
        raw = fh.read()
    out = {}

    def walk(cluster, where):
        table = b""
        while cluster < 0x0FFFFFF8:
            at = DATA + (cluster - 2) * SECTOR
            table += raw[at:at + SECTOR]
            cluster = struct.unpack_from("<I", raw, RESERVED * SECTOR + cluster * 4)[0] & END
        found, parts = out.setdefault(where, []), []
        for at in range(0, len(table), 32):
            e = table[at:at + 32]
            if e[0] == 0:
                break
            if e[0] == 0xE5:
                parts = []
            elif e[11] == 0x0F:
                parts.append(e)
            elif not e[11] & 8 and e[0] != 0x2E:
                short, name = e[:11], None
                if parts:
                    if [p[0] for p in parts] != [n | (0x40 if n == len(parts) else 0) for n in range(len(parts), 0, -1)] \
                            or {p[13] for p in parts} != {checksum(short)}:
                        raise ValueError(f"{where}: the long name before {short!r}")
                    name = b"".join(p[1:11] + p[14:26] + p[28:] for p in reversed(parts)).decode("utf-16-le").split("\0")[0]
                found.append((short, name))
                if e[11] & 0x10:
                    walk(struct.unpack_from("<H", e, 20)[0] << 16 | struct.unpack_from("<H", e, 26)[0], f"{where}/{name or short.decode('cp850').strip()}")
                parts = []

    walk(2, "")
    return out
