#!/usr/bin/env python3
"""PaperPlane's notices file: /usr/share/doc/paperplane/LICENSES on every system. Run with python3 -I.

  python3 -I tools/licences.py write     writes the file (manifest/licences.json "out") from the pinned sources
  python3 -I tools/licences.py check     the file is what write would make; exit 1 if not, 2 if a source is missing

manifest/licences.json lists each component (section, name, version, licence, url, where it is on the card) and its
licence and notice texts. A text comes from a file of the download cache (tools/fetch.py: archive, archive_sha256;
path: a member of a tar archive or of a .deb's data; lines: [first, last], 1-based, inclusive) or from a file of this
repository (repo). Texts are copied byte for byte, never retyped. A text equal to one printed earlier is printed once
and named again by reference. Downloads are untrusted: their members are read as data, never extracted or run.
"""

import io
import json
import os
import sys
import tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import fetch  # noqa: E402  (the download cache)

MANIFEST = os.path.join(ROOT, "manifest", "licences.json")
RULE = "=" * 79
THIN = "-" * 79
INTRO = ("PaperPlane licence notices\n\n"
         "The licences and notices of PaperPlane and of the third-party components in this system, copied from each\n"
         "component's source. Each Debian package's own notice is in /usr/share/doc/<package>/copyright.\n")


class Missing(Exception):
    """A pinned source the download cache does not hold."""


def load(path: str = MANIFEST) -> dict:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if doc.get("format") != 1 or not isinstance(doc.get("components"), list) or not doc["components"]:
        raise SystemExit(f"{path}: needs format 1 and a list of components")
    for comp in doc["components"]:
        if not (isinstance(comp.get("name"), str) and isinstance(comp.get("licence"), str)
                and isinstance(comp.get("texts"), list) and comp["texts"]):
            raise SystemExit(f"{path}: {comp.get('name')!r}: needs name, licence and texts")
        for text in comp["texts"]:
            if ("repo" in text) == ("archive" in text):
                raise SystemExit(f"{path}: {comp['name']}: each text names repo or archive")
    return doc


def _deb_data(blob: bytes) -> tarfile.TarFile:
    """The data archive of a .deb (an ar archive), opened from memory."""
    if blob[:8] != b"!<arch>\n":
        raise ValueError("not a .deb")
    at = 8
    while at + 60 <= len(blob):
        name, size = blob[at:at + 16].decode().strip(), int(blob[at + 48:at + 58])
        body = blob[at + 60:at + 60 + size]
        at += 60 + size + (size & 1)
        if name.startswith("data.tar"):
            return tarfile.open(fileobj=io.BytesIO(body), mode="r:*")
    raise ValueError("no data archive in the .deb")


def _members(archive: str, sha256: str, paths: set) -> dict:
    """{path: bytes} of these members of one cached archive (a tar archive or a .deb's data), read in one pass;
    None for the whole file. Raises Missing when the cache lacks the archive."""
    path = fetch.entry_path(sha256)
    if not os.path.isfile(path):
        raise Missing(f"{archive} ({sha256[:12]}) is not in the download cache")
    with open(path, "rb") as fh:
        blob = fh.read()
    out = {None: blob} if None in paths else {}
    wanted = paths - {None}
    if wanted:
        tar = _deb_data(blob) if archive.endswith(".deb") else tarfile.open(fileobj=io.BytesIO(blob), mode="r:*")
        with tar:
            for member in tar:
                if member.name in wanted and member.isfile():
                    out[member.name] = tar.extractfile(member).read()
                    # Done at the last one wanted: the rest of a kernel or Mesa archive is seconds of decompression.
                    if len(out) - (None in out) == len(wanted):
                        break
        for name in sorted(wanted - set(out)):
            raise SystemExit(f"{archive}: no file {name}")
    return out


def _cut(text: dict, data: bytes) -> bytes:
    if "lines" not in text:
        return data
    first, last = text["lines"]
    lines = data.splitlines(keepends=True)
    if not 1 <= first <= last <= len(lines):
        raise SystemExit(f"{text.get('archive') or text['repo']}: lines {first}-{last} of {len(lines)}")
    return b"".join(lines[first - 1:last])


def label(text: dict) -> str:
    name = os.path.basename(text.get("path") or text.get("repo") or text["archive"])
    return name + (f", lines {text['lines'][0]}-{text['lines'][1]}" if "lines" in text else "")


def render(doc: dict, texts: dict) -> bytes:
    """The notices file from the components and their texts ({(component index, text index): bytes})."""
    out, seen, section = [INTRO.encode()], {}, None
    for ci, comp in enumerate(doc["components"]):
        if comp["section"] != section:
            section = comp["section"]
            out.append(f"\n{RULE}\n{section.upper()}\n{RULE}\n".encode())
        head = comp["name"] + (f" {comp['version']}" if comp.get("version") else "")
        out.append(f"\n{THIN}\n{head}\nLicence: {comp['licence']}\nSource: {comp['url']}\nOn the card: {comp['where']}\n"
                   f"{THIN}\n".encode())
        for ti, text in enumerate(comp["texts"]):
            data = texts[(ci, ti)]
            if data in seen:
                out.append(f"\n[{label(text)}] The same text as [{seen[data]}], above.\n".encode())
                continue
            seen[data] = f"{label(text)}] of [{head}"
            out.append(f"\n[{label(text)}]\n\n".encode())
            out.append(data if data.endswith(b"\n") else data + b"\n")
    return b"".join(out)


def gather(doc: dict, root: str = ROOT, only=None) -> dict:
    """{(component index, text index): bytes} of every text, each archive read once. only: the archive SHA-256s to
    read (the others' texts are left out); None reads all and raises Missing for one the cache lacks."""
    by_archive, out = {}, {}
    for ci, comp in enumerate(doc["components"]):
        for ti, text in enumerate(comp["texts"]):
            if "repo" in text:
                with open(os.path.join(root, text["repo"]), "rb") as fh:
                    out[(ci, ti)] = _cut(text, fh.read())
            elif only is None or text["archive_sha256"] in only:
                by_archive.setdefault((text["archive"], text["archive_sha256"]), []).append((ci, ti, text))
    for (archive, sha256), items in sorted(by_archive.items()):
        members = _members(archive, sha256, {t.get("path") for _, _, t in items})
        for ci, ti, text in items:
            out[(ci, ti)] = _cut(text, members[text.get("path")])
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv not in (["write"], ["check"]):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    doc = load()
    out = os.path.join(ROOT, doc["out"])
    try:
        made = render(doc, gather(doc))
    except Missing as exc:
        print(f"licences: {exc} (python3 -I tools/fetch.py fill)", file=sys.stderr)
        return 2
    if argv == ["write"]:
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as fh:
            fh.write(made)
        print(f"{doc['out']}: {len(made)} bytes, {len(doc['components'])} components")
        return 0
    with open(out, "rb") as fh:
        if fh.read() != made:
            print(f"licences: {doc['out']} is not what manifest/licences.json makes (tools/licences.py write)",
                  file=sys.stderr)
            return 1
    print(f"{doc['out']}: matches its {len(doc['components'])} components' sources")
    return 0


if __name__ == "__main__":
    sys.exit(main())
