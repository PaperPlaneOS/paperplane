#!/usr/bin/env python3
"""Reads ELF headers as data: machine, interpreter, DT_NEEDED, SONAME, RUNPATH, imports.

Nothing is executed or loaded. Safe for third-party binaries on the host. Run with
python3 -I so that nothing beside an inspected file can be imported.

    python3 -I tools/elf_deps.py FILE_OR_DIR...          text report
    python3 -I tools/elf_deps.py --json FILE_OR_DIR...   JSON report

Also imported by the image builders (image/) and tests/integration/test_diag_image.py.
"""

from __future__ import annotations

import json
import os
import stat
import struct
import sys

PT_LOAD, PT_DYNAMIC, PT_INTERP = 1, 2, 3
DT_NULL, DT_NEEDED, DT_STRTAB, DT_SONAME, DT_RPATH, DT_RUNPATH = 0, 1, 5, 14, 15, 29
DT_HASH, DT_SYMTAB, DT_SYMENT, DT_GNU_HASH = 4, 6, 11, 0x6ffffef5
DT_VERNEED, DT_VERNEEDNUM = 0x6ffffffe, 0x6fffffff
EM_NAMES = {3: "x86", 40: "ARM", 62: "x86-64", 183: "AArch64"}


class NotElf(Exception):
    pass


def parse_elf(blob: bytes) -> dict:
    """Returns the fields of one ELF image. Raises NotElf for anything else."""
    if len(blob) < 64 or blob[:4] != b"\x7fELF":
        raise NotElf("no ELF magic")
    if blob[4] != 2 or blob[5] != 1:
        # Only 64-bit little-endian matters here. A 32-bit file is reported as such.
        return {"class": "ELF32" if blob[4] == 1 else "other", "machine": None,
                "interp": None, "needed": [], "soname": None, "runpath": [], "verneed": {}}
    e_type, e_machine = struct.unpack("<HH", blob[16:20])
    e_phoff = struct.unpack("<Q", blob[32:40])[0]
    e_phentsize, e_phnum = struct.unpack("<HH", blob[54:58])
    interp = None
    dynamic = None
    loads = []
    for i in range(e_phnum):
        ph = blob[e_phoff + i * e_phentsize:e_phoff + (i + 1) * e_phentsize]
        if len(ph) < 56:
            raise NotElf("truncated program header")
        p_type = struct.unpack("<I", ph[:4])[0]
        p_offset, p_vaddr, _paddr, p_filesz = struct.unpack("<QQQQ", ph[8:40])
        if p_type == PT_INTERP:
            interp = blob[p_offset:p_offset + p_filesz].rstrip(b"\0").decode("utf-8", "replace")
        elif p_type == PT_DYNAMIC:
            dynamic = (p_offset, p_filesz)
        elif p_type == PT_LOAD:
            loads.append((p_vaddr, p_offset, p_filesz))

    def vaddr_to_offset(addr: int):
        for vaddr, offset, size in loads:
            if vaddr <= addr < vaddr + size:
                return addr - vaddr + offset
        return None

    needed_off, soname_off, run_off = [], None, []
    strtab = None
    verneed_addr, verneed_num = None, 0
    if dynamic:
        pos, end = dynamic[0], dynamic[0] + dynamic[1]
        while pos + 16 <= end:
            tag, val = struct.unpack("<qQ", blob[pos:pos + 16])
            pos += 16
            if tag == DT_NULL:
                break
            if tag == DT_NEEDED:
                needed_off.append(val)
            elif tag == DT_SONAME:
                soname_off = val
            elif tag in (DT_RPATH, DT_RUNPATH):
                run_off.append(val)
            elif tag == DT_STRTAB:
                strtab = vaddr_to_offset(val)
            elif tag == DT_VERNEED:
                verneed_addr = val
            elif tag == DT_VERNEEDNUM:
                verneed_num = val

    def dyn_str(off: int) -> str:
        if strtab is None:
            raise NotElf("no string table")
        end = blob.index(b"\0", strtab + off)
        return blob[strtab + off:end].decode("utf-8", "replace")

    verneed = {}
    if verneed_addr is not None and verneed_num:
        at = vaddr_to_offset(verneed_addr)
        for _ in range(verneed_num if at is not None else 0):
            _ver, cnt, file_off, aux, nxt = struct.unpack("<HHIII", blob[at:at + 16])
            versions = []
            aux_at = at + aux
            for _a in range(cnt):
                _hash, _flags, _other, name, anext = struct.unpack("<IHHII", blob[aux_at:aux_at + 16])
                versions.append(dyn_str(name))
                aux_at += anext
            verneed[dyn_str(file_off)] = sorted(versions)
            if not nxt:
                break
            at += nxt

    return {
        "class": "ELF64",
        "machine": EM_NAMES.get(e_machine, str(e_machine)),
        "e_type": e_type,
        "interp": interp,
        "needed": [dyn_str(o) for o in needed_off],
        "soname": dyn_str(soname_off) if soname_off is not None else None,
        "runpath": [dyn_str(o) for o in run_off],
        "verneed": verneed,
        "dynamic": dynamic is not None,
    }


def dynamic_imports(blob: bytes):
    """Names of the undefined dynamic symbols: what the file takes from its libraries.

    Read the way the loader finds them, from the dynamic segment: DT_SYMTAB and DT_STRTAB, with
    the symbol count from DT_HASH or DT_GNU_HASH, so a file without section headers reads the
    same. Returns an empty set for a file with no dynamic symbol table (a static program), and
    None when there is a table but no hash table to size it (a caller must treat that as
    unknown)."""
    if len(blob) < 64 or blob[:4] != b"\x7fELF" or blob[4] != 2 or blob[5] != 1:
        raise NotElf("not a 64-bit little-endian ELF")
    e_phoff = struct.unpack("<Q", blob[32:40])[0]
    e_phentsize, e_phnum = struct.unpack("<HH", blob[54:58])
    dynamic, loads = None, []
    for i in range(e_phnum):
        ph = blob[e_phoff + i * e_phentsize:e_phoff + i * e_phentsize + 56]
        if len(ph) < 56:
            raise NotElf("truncated program header")
        p_type = struct.unpack("<I", ph[:4])[0]
        p_offset, p_vaddr, _paddr, p_filesz = struct.unpack("<QQQQ", ph[8:40])
        if p_type == PT_DYNAMIC:
            dynamic = (p_offset, p_filesz)
        elif p_type == PT_LOAD:
            loads.append((p_vaddr, p_offset, p_filesz))
    if dynamic is None:
        return set()

    def at(addr):
        for vaddr, offset, size in loads:
            if vaddr <= addr < vaddr + size:
                return addr - vaddr + offset
        raise NotElf(f"address {addr:#x} is in no PT_LOAD")

    tags = {}
    pos, end = dynamic[0], dynamic[0] + dynamic[1]
    while pos + 16 <= end:
        tag, val = struct.unpack("<qQ", blob[pos:pos + 16])
        pos += 16
        if tag == DT_NULL:
            break
        tags.setdefault(tag, val)
    if DT_SYMTAB not in tags:
        return set()
    if DT_STRTAB not in tags:
        raise NotElf("DT_SYMTAB without DT_STRTAB")
    symtab, strtab, entsize = at(tags[DT_SYMTAB]), at(tags[DT_STRTAB]), tags.get(DT_SYMENT, 24)
    if DT_HASH in tags:
        count = struct.unpack("<I", blob[at(tags[DT_HASH]) + 4:at(tags[DT_HASH]) + 8])[0]
    elif DT_GNU_HASH in tags:
        h = at(tags[DT_GNU_HASH])
        nbuckets, symoffset, bloom_size, _shift = struct.unpack("<IIII", blob[h:h + 16])
        buckets_at = h + 16 + 8 * bloom_size
        buckets = struct.unpack(f"<{nbuckets}I", blob[buckets_at:buckets_at + 4 * nbuckets])
        count = max([symoffset] + list(buckets))
        if count > symoffset:
            chain_at = buckets_at + 4 * nbuckets
            while not struct.unpack("<I", blob[chain_at + 4 * (count - symoffset):][:4])[0] & 1:
                count += 1
            count += 1
    else:
        return None
    names = set()
    for index in range(1, count):
        sym = symtab + index * entsize
        name_off, _info, _other, shndx = struct.unpack("<IBBH", blob[sym:sym + 8])
        if shndx != 0 or not name_off:
            continue
        stop = blob.index(b"\0", strtab + name_off)
        names.add(blob[strtab + name_off:stop].decode("utf-8", "replace"))
    return names


def parse_file(path: str):
    """Returns the fields for a regular file, or None if it is not ELF."""
    with open(path, "rb") as fh:
        if fh.read(4) != b"\x7fELF":
            return None
        fh.seek(0)
        blob = fh.read()
    try:
        return parse_elf(blob)
    except NotElf:
        return None


def walk(paths):
    for path in paths:
        if os.path.isdir(path) and not os.path.islink(path):
            for base, dirs, files in os.walk(path):
                dirs.sort()
                for name in sorted(files):
                    yield os.path.join(base, name)
        else:
            yield path


def report(paths) -> dict:
    out = {}
    for path in walk(paths):
        if os.path.islink(path) or not stat.S_ISREG(os.lstat(path).st_mode):
            continue
        info = parse_file(path)
        if info is not None:
            out[path] = info
    return out


def resolve_closure(seeds: dict, library_lookup) -> dict:
    """Walks DT_NEEDED transitively.

    seeds: {name: parsed ELF}. library_lookup(soname) returns (path, parsed ELF) or None.
    Returns {"resolved": {soname: path}, "missing": {soname: [needed by...]},
             "wrong_machine": [...], "order": [...]}.
    """
    resolved, missing, wrong, order = {}, {}, [], []
    pending = [(name, info) for name, info in sorted(seeds.items())]
    while pending:
        owner, info = pending.pop(0)
        for lib in info.get("needed", []):
            if lib in resolved:
                continue
            found = library_lookup(lib)
            if found is None:
                missing.setdefault(lib, []).append(owner)
                continue
            path, parsed = found
            if parsed is None or parsed.get("machine") != "AArch64":
                wrong.append((lib, path))
                continue
            resolved[lib] = path
            order.append(lib)
            pending.append((lib, parsed))
    return {"resolved": resolved, "missing": missing, "wrong_machine": wrong, "order": order}


def main(argv) -> int:
    as_json = False
    if argv and argv[0] == "--json":
        as_json = True
        argv = argv[1:]
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    data = report(argv)
    if as_json:
        json.dump(data, sys.stdout, indent=1, sort_keys=True)
        print()
        return 0
    for path, info in data.items():
        print(f"{path}\n  {info['class']} {info['machine']} interp={info['interp']} "
              f"soname={info['soname']} runpath={info['runpath']}")
        for lib in info["needed"]:
            print(f"    NEEDED {lib}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
