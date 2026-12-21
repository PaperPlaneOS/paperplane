#!/usr/bin/env python3
"""locks/: the expected output hashes, kept apart from the pins that name the inputs.

A pins file (a chip.json, a manifest/ file, a build record of packages/) names what goes into a build. Its lock,
locks/<the pins file's path>, holds what the build gives (the hash of every output the image builder takes) and the
hash of the in-repository inputs each output was built from, so an input changed without a new build is refused.

read() gives a pins file with its lock merged in (a value in both is refused). `locks.py split FILE` moves the paths
SPEC names out of FILE into its lock; `locks.py check` checks every lock against SPEC and its pins file. Host only,
standard library only.
"""
from __future__ import annotations

import fnmatch
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCKS_DIR = "locks"
FORMAT = 1
# The files a host's file manager leaves in a folder it shows (Finder's .DS_Store). Never a build input: every check
# that walks a pinned or hashed folder (here, tools/pkg.py, image/) skips these names, and only these.
HOST_FILES = frozenset({".DS_Store"})

_CHIP = [
    ("kernel", "pins"), ("kernel", "config_sha256"),
    ("busybox_boot", "sha256"), ("busybox_boot", "bytes"),
    ("u_boot", "variants", "*", "sha256"), ("u_boot", "variants", "*", "loader_range_sha256"),
    ("u_boot", "variants", "*", "config_sha256"),
    ("loader", "range_sha256"),
    ("games", "modules", "*", "archive_sha256"), ("games", "modules", "*", "files"),
    ("games", "modules", "*", "sets", "*", "files"),
    ("wireless", "modules"), ("ports", "modules"), ("bluetooth", "modules"), ("netapps", "modules"),
    ("bt_audio", "modules"),
    ("wireless", "tools", "binaries", "*", "sha256"), ("wireless", "tools", "binaries", "*", "bytes"),
    ("*", "binaries", "*", "sha256"), ("*", "binaries", "*", "bytes"),
    ("bluetooth", "agent", "sha256"), ("bluetooth", "agent", "bytes"),
]
_LOADER = [("outputs*", "*", "*", "sha256"), ("outputs*", "*", "*", "size")]
# The paths of each pins file that belong in its lock ("*" and the like match a key, fnmatch).
SPEC = {
    "chips/rk3326/chip.json": _CHIP,
    "chips/h700/chip.json": _CHIP,
    "chips/h700/loader/pins.json": _LOADER,
    "chips/rk3326/loader-mainline/pins.json": _LOADER,
    "manifest/a10mini-v4-image-inputs.json": [("kernel", "pins")],
    "manifest/r36s-image-inputs.json": [("kernel", "pins")],
    "manifest/r36s-universal-image-inputs.json": [("kernel", "pins")],
    "manifest/r36h-promax-image-inputs.json": [("kernel", "pins")],
    "manifest/rg-sp-image-inputs.json": [("kernel", "pins")],
    "manifest/rg34xx-image-inputs.json": [("kernel", "pins")],
    "manifest/rg40xxh-image-inputs.json": [("kernel", "pins")],
    "manifest/rg35xx-plus-image-inputs.json": [("kernel", "pins")],
    "manifest/rg35xx-sp-image-inputs.json": [("kernel", "pins")],
    "manifest/rg40xxv-image-inputs.json": [("kernel", "pins")],
    "manifest/rgcubexx-image-inputs.json": [("kernel", "pins")],
    "manifest/rg35xx-h-image-inputs.json": [("kernel", "pins")],
    "manifest/rg35xx-pro-image-inputs.json": [("kernel", "pins")],
    "manifest/rg34xx-sp-image-inputs.json": [("kernel", "pins")],
    "manifest/rg28xx-image-inputs.json": [("kernel", "pins")],
    "packages/busybox/pins.json": [("outputs", "*", "sha256"), ("outputs", "*", "bytes")],
    "packages/mesa/pins.json": [("install",)],
    "manifest/ports-build.json": [("install",)],
    "manifest/portlibs-build.json": [("install",)],
    "packages/retroarch/pins.json": [("outputs", "*", "sha256"), ("outputs", "*", "bytes")],
    "packages/ppsspp-standalone/pins.json": [("outputs", "*", "sha256"), ("outputs", "*", "bytes")],
    "packages/libretro/pins.json": [("cores", "*", "*", "sha256"), ("cores", "*", "*", "bytes"),
                                    ("system_files", "*", "*", "sha256"), ("system_files", "*", "*", "bytes")],
}


class LockError(Exception):
    pass


def lock_path(rel: str) -> str:
    """The lock of a pins file (a repository path): locks/<that path>."""
    return f"{LOCKS_DIR}/{rel}"


def _load(path: str, what: str):
    with open(path, "rb") as fh:
        try:
            return json.load(fh)
        except ValueError as exc:
            raise LockError(f"{what}: not JSON ({exc})")


def read_lock(root: str, rel: str):
    """The locked values of a pins file (its lock's "locked"), or None when it has no lock."""
    lrel = lock_path(rel)
    path = os.path.join(root, lrel)
    if not os.path.isfile(path):
        return None
    lock = _load(path, lrel)
    if not isinstance(lock, dict) or lock.get("format") != FORMAT or lock.get("of") != rel \
            or not isinstance(lock.get("locked"), dict) or set(lock) - {"format", "of", "comment", "locked"}:
        raise LockError(f"{lrel}: a lock is {{format: {FORMAT}, of: {rel!r}, comment, locked: {{...}}}}")
    return lock["locked"]


def merge(pins, locked, where: str, path=()):
    """pins with the locked values in: objects merge key by key; a value in both is refused."""
    out = dict(pins)
    for key, value in locked.items():
        at = path + (key,)
        if key not in pins:
            out[key] = value
        elif isinstance(pins[key], dict) and isinstance(value, dict):
            out[key] = merge(pins[key], value, where, at)
        else:
            raise LockError(f"{where}: {'.'.join(at)} is in the pins file and in its lock: each value has one place "
                            f"(tools/locks.py split)")
    return out


def merged(doc, root: str, rel: str):
    """A pins file already read (doc) with its lock merged in. A pins file SPEC names that has no lock and holds none
    of its locked values is refused: its lock is missing (a merged copy, as tests write, reads as it is)."""
    locked = read_lock(root, rel)
    if not isinstance(doc, dict):
        return doc
    if locked is None:
        if rel in SPEC and not split_doc(doc, SPEC[rel])[1]:
            raise LockError(f"{rel}: its lock {lock_path(rel)} is missing (tools/locks.py)")
        return doc
    return merge(doc, locked, f"{rel} and {lock_path(rel)}")


def read(root: str, rel: str):
    """A pins file of the repository at root (rel: its repository path) with its lock merged in."""
    return merged(_load(os.path.join(root, rel), rel), root, rel)


def _paths(node, pattern, at=()):
    """The paths of node that pattern matches (a tuple of fnmatch patterns, one per key)."""
    if not pattern:
        yield at
        return
    if not isinstance(node, dict):
        return
    for key in list(node):
        if fnmatch.fnmatchcase(key, pattern[0]):
            yield from _paths(node[key], pattern[1:], at + (key,))


def _pop(node, path):
    for key in path[:-1]:
        node = node[key]
    return node.pop(path[-1])


def _put(node, path, value):
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value


def split_doc(doc: dict, spec, moved: list = None) -> tuple:
    """(doc without the locked values, the locked values) for a pins file's spec; moved, when given, gets each
    (path, value) taken out."""
    doc = json.loads(json.dumps(doc))
    locked = {}
    for pattern in spec:
        for path in list(_paths(doc, pattern)):
            value = _pop(doc, path)
            _put(locked, path, value)
            if moved is not None:
                moved.append((path, value))
    return doc, locked


def missing(doc: dict, spec) -> list:
    """The locked values an item of a pins file (with its lock merged in) lacks: under every key a SPEC path reaches
    through a pattern ("*": each binary, module set, U-Boot variant, loader build) or that names a package output
    ("package" and "output"), the value the path ends in. A fixed path (kernel.pins, a chip's kernel.config_sha256) is
    left to its reader, which refuses a missing one."""
    out = []
    for pattern in spec:
        for path in _paths(doc, pattern[:-1]):
            node = doc
            for key in path:
                node = node[key]
            if not isinstance(node, dict):
                continue
            if not (any("*" in p for p in pattern[:-1]) or ("package" in node and "output" in node)):
                continue
            if not any(fnmatch.fnmatchcase(key, pattern[-1]) for key in node):
                out.append(".".join(path + (pattern[-1],)))
    return sorted(out)


def dump(doc, indent: int) -> str:
    return json.dumps(doc, indent=indent, ensure_ascii=False) + "\n"


def indent_of(text: str) -> int:
    """The indent a JSON file of this repository uses (1 or 2 spaces)."""
    for line in text.splitlines()[1:]:
        if line.strip():
            return len(line) - len(line.lstrip(" ")) or 2
    return 2


def write_lock(root: str, rel: str, locked: dict, comment: str) -> None:
    path = os.path.join(root, lock_path(rel))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(dump({"format": FORMAT, "of": rel, "comment": comment, "locked": locked}, 1))


COMMENT = ("The expected outputs of {rel}'s builds (tools/locks.py): checked by the image builder and tools/pkg.py "
           "check. Changed by a new build (tools/locks.py split), reviewed as a diff.")


def split(root: str, rel: str) -> int:
    """Moves the locked values of a pins file into its lock, each replacing the lock's whole value at its path (a key
    the rebuilt record lacks goes from the lock too). Returns how many values moved; a file SPEC does not name
    moves nothing."""
    spec = SPEC.get(rel)
    if spec is None:
        return 0
    path = os.path.join(root, rel)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    moved = []
    doc, locked = split_doc(json.loads(text), spec, moved)
    if not locked:
        return 0
    lock = read_lock(root, rel) or {}
    for at, value in moved:
        _put(lock, at, value)
    comment = COMMENT.format(rel=rel)
    lpath = os.path.join(root, lock_path(rel))
    if os.path.isfile(lpath):
        comment = _load(lpath, lock_path(rel)).get("comment", comment)
    write_lock(root, rel, lock, comment)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(dump(doc, indent_of(text)))
    return sum(1 for _ in _leaves(locked))


def _leaves(node):
    if isinstance(node, dict):
        for value in node.values():
            yield from _leaves(value)
    else:
        yield node


def check(root: str = ROOT) -> list:
    """Every lock against its pins file: one per file SPEC names, none for another; nothing locked left in a pins
    file; every locked path one SPEC names; the merge refuses nothing; no item lacks a locked value (missing). A list
    of problems."""
    bad = []
    for rel, spec in sorted(SPEC.items()):
        if not os.path.isfile(os.path.join(root, rel)):
            bad.append(f"{rel}: no such pins file (tools/locks.py SPEC)")
            continue
        try:
            locked = read_lock(root, rel)
            doc = _load(os.path.join(root, rel), rel)
            left = split_doc(doc, spec)[1]
            if left:
                bad.append(f"{rel}: locked values in the pins file: {', '.join(sorted(left))} (tools/locks.py split)")
            if locked is None:
                bad.append(f"{rel}: no lock {lock_path(rel)}")
                continue
            rest, inside = split_doc(locked, spec)
            if _has_leaf(rest):
                bad.append(f"{lock_path(rel)}: values SPEC does not lock")
            lost = missing(merged(doc, root, rel), spec)
            if lost:
                bad.append(f"{lock_path(rel)}: no {', '.join(lost)} (each item's locked values are in its lock)")
        except LockError as exc:
            bad.append(str(exc))
    for dp, dn, fn in os.walk(os.path.join(root, LOCKS_DIR)):
        dn.sort()
        for n in sorted(fn):
            if n in HOST_FILES:
                continue
            lrel = os.path.relpath(os.path.join(dp, n), root)
            if lrel[len(LOCKS_DIR) + 1:] not in SPEC:
                bad.append(f"{lrel}: the lock of no pins file SPEC names")
    return bad


def _has_leaf(node) -> bool:
    if isinstance(node, dict):
        return any(_has_leaf(v) for v in node.values())
    return True


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["split"] and len(argv) == 2:
        rel = os.path.relpath(os.path.abspath(argv[1]), ROOT)
        print(f"{rel}: {split(ROOT, rel)} values locked")
        return 0
    if argv == ["check"]:
        bad = check(ROOT)
        for line in bad:
            print(line, file=sys.stderr)
        print("locks: " + ("as SPEC says" if not bad else f"{len(bad)} problems"))
        return 1 if bad else 0
    print("usage: locks.py split FILE | check", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
