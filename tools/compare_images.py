#!/usr/bin/env python3
"""Compare two PaperPlane images file by file: what differs, and whether only what a change expects.

    python3 -I tools/compare_images.py OLD.img NEW.img [--json] [--expect expected.txt]

It lists the image sizes, the MBR bytes that differ by region, the range before the first partition (the loader),
each partition's added, removed and changed paths (FAT and ext2/3/4 as files, any other as one SHA-256), and any bytes
after the last partition.

--expect FILE says what MAY differ, one item a line ("#" starts a comment):
    build-id          the root's /etc/paperplane-build-id (or its older name, /etc/a10diag-build-id)
    disk-signature    MBR bytes 440-443 (the builders derive them from the build id)
    loader            the range before the first partition
    /lib/paperplane/x a root path (the same as root:/lib/paperplane/x); shell patterns allowed (*, ?, [])
    boot:/README.txt  a path on BOOT, the first FAT partition (matched without case)
    p3:/x             a path on partition 3
Exit status: 0 identical, or only what was allowed; 1 anything else differs (listed under "NOT EXPECTED"); 2 an image
could not be read, or bad arguments.

Host only, standard library only. Both images are opened read-only; devices and anything under /dev are refused.
"""

import argparse
import fnmatch
import hashlib
import importlib.util
import json
import os
import stat
import sys

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
SECTOR = 512
CHUNK = 1024 * 1024
TOOL_VERSION = "1"
SIGNATURE = (440, 444)
# The build id file; the second name is the file's older name (older baselines).
BUILD_ID_PATHS = ("/etc/paperplane-build-id", "/etc/a10diag-build-id")
WORDS = ("build-id", "disk-signature", "loader")


def _load(name, filename):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ii = _load("inspect_image", "inspect_image.py")
v4 = _load("image.common", os.path.join("..", "image", "common.py"))


class CompareError(Exception):
    """An image could not be read as far as the comparison needs."""


class Window:
    """Bytes start..start+length of an image, read on demand, indexed from 0 (for Ext4)."""

    def __init__(self, img, start: int, length: int) -> None:
        self.img, self.start, self.length = img, start, length

    def __len__(self) -> int:
        return self.length

    def __getitem__(self, key):
        if isinstance(key, slice):
            a, b, _step = key.indices(self.length)
            return self.img.read(self.start + a, b - a) if b > a else b""
        if key < 0:
            key += self.length
        data = self.img.read(self.start + key, 1)
        if not data:
            raise IndexError(key)
        return data[0]


def sha256_chunks(chunks) -> str:
    h = hashlib.sha256()
    for part in chunks:
        h.update(part)
    return h.hexdigest()


def range_sha256(img, start: int, end: int) -> str:
    return sha256_chunks(data for _pos, data in img.chunks(start, end))


# ------------------------------------------------------------------ reading ---

def fat_listing(img, start: int, bpb: dict) -> dict:
    """{path: {"type", "size", "sha256"}} for every entry of a FAT volume."""
    notes = []
    reader = ii.FatReader(img, start, bpb, notes)
    out = {}
    for entry in reader.walk():
        if entry["dir"]:
            out[entry["path"]] = {"type": "dir"}
        else:
            out[entry["path"]] = {"type": "file", "size": entry["size"],
                                  "sha256": sha256_chunks(reader.read_file(entry["first_cluster"], entry["size"]))}
    if notes:
        raise CompareError("FAT: " + "; ".join(notes))
    return out


def ext_listing(img, start: int, length: int) -> dict:
    """{path: {"type", "mode", "uid", "gid", ...}} for every path of an ext filesystem (Ext4 reader)."""
    try:
        fs = v4.Ext4(Window(img, start, length))
        tree = fs.walk()
        out = {}
        for path, ino in tree.items():
            info = fs.inode(ino)
            mode = info["mode"]
            item = {"mode": f"{stat.S_IMODE(mode):04o}", "uid": info["uid"], "gid": info["gid"]}
            if stat.S_ISDIR(mode):
                item["type"] = "dir"
            elif stat.S_ISLNK(mode):
                item["type"] = "link"
                item["target"] = fs.read(ino).decode("utf-8", "replace")
            elif stat.S_ISREG(mode):
                data = fs.read(ino)
                item.update(type="file", size=len(data), sha256=hashlib.sha256(data).hexdigest())
            else:
                item["type"] = f"other:{stat.S_IFMT(mode):o}"
            out[path] = item
        return out
    except v4.BuildError as exc:
        raise CompareError(f"ext filesystem at byte {start}: {exc}") from exc


def read_image(path: str) -> dict:
    """Everything the comparison looks at, from one image."""
    resolved = ii.check_image_path(path)
    img = ii.Image(resolved)
    try:
        notes = []
        mbr = img.read(0, SECTOR)
        table = ii.parse_mbr(img, notes)
        parts = []
        for p in table.get("partitions", []):
            start, length = p["start_lba"] * SECTOR, p["sectors"] * SECTOR
            # An entry whose partition starts at or past the image end has no bytes in the image (PaperPlane's
            # SYSTEM-B): compared by its table entry only.
            fs = (ii.probe_filesystem(img, start) or {}) if start < img.size else {"type": "not-in-image"}
            kind = fs.get("type", "unknown")
            item = {"number": p["number"], "type_id": p["type_id"], "start": p["start_lba"],
                    "sectors": p["sectors"], "fs": kind}
            if kind in ("fat12", "fat16", "fat32"):
                item["label"] = fs.get("volume_label", "")
                item["files"] = fat_listing(img, start, fs)
            elif kind in ("ext2", "ext3", "ext4"):
                item["label"] = fs.get("label", "")
                item["files"] = ext_listing(img, start, length)
            else:
                item["sha256"] = range_sha256(img, start, start + length)
            parts.append(item)
        first = min([p["start"] for p in parts], default=1)
        # A partition may run past the image end (a file system smaller than its partition, or an entry only).
        last_end = max([min(p["start"] + p["sectors"], img.size // SECTOR) for p in parts], default=1)
        return {"path": path, "size": img.size, "mbr": mbr, "partitions": parts, "first_start": first,
                "last_end": last_end, "img": img}
    except BaseException:
        img.close()
        raise


# ---------------------------------------------------------------- comparing ---

def mbr_region(offset: int) -> str:
    if offset < 440:
        return "boot code"
    if offset < 444:
        return "disk signature"
    if offset < 446:
        return "reserved"
    if offset < 510:
        return "partition table"
    return "boot mark"


def diff_files(old: dict, new: dict) -> dict:
    """{"added": [path], "removed": [path], "changed": [{"path", "fields": {name: [old, new]}}]}."""
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = []
    for path in sorted(set(old) & set(new)):
        a, b = old[path], new[path]
        fields = {k: [a.get(k), b.get(k)] for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}
        if fields:
            changed.append({"path": path, "fields": fields})
    return {"added": added, "removed": removed, "changed": changed}


def first_diff_sector(img_a, img_b, start: int, end: int):
    """(first differing sector or None, number of differing sectors) in sectors start..end-1."""
    first, count = None, 0
    pos = start * SECTOR
    stop = end * SECTOR
    while pos < stop:
        size = min(CHUNK, stop - pos)
        a, b = img_a.read(pos, size), img_b.read(pos, size)
        if a != b:
            for at in range(0, max(len(a), len(b)), SECTOR):
                if a[at:at + SECTOR] != b[at:at + SECTOR]:
                    sector = (pos + at) // SECTOR
                    first = sector if first is None else first
                    count += 1
        pos += size
    return first, count


def compare(old: dict, new: dict) -> dict:
    report = {"tool_version": TOOL_VERSION, "old": {"path": old["path"], "size": old["size"]},
              "new": {"path": new["path"], "size": new["size"]}}
    report["size_equal"] = old["size"] == new["size"]
    mbr_diff = [i for i in range(SECTOR) if old["mbr"][i:i + 1] != new["mbr"][i:i + 1]]
    regions = {}
    for i in mbr_diff:
        regions.setdefault(mbr_region(i), []).append(i)
    report["mbr"] = {"differing_bytes": mbr_diff,
                     "regions": {k: [v[0], v[-1]] for k, v in regions.items()},
                     "disk_signature": [old["mbr"][440:444][::-1].hex(), new["mbr"][440:444][::-1].hex()]}
    layout = lambda img: [{k: p[k] for k in ("number", "type_id", "start", "sectors", "fs")}
                          for p in img["partitions"]]
    report["partition_table"] = {"old": layout(old), "new": layout(new), "equal": layout(old) == layout(new)}
    end = min(old["first_start"], new["first_start"])
    first, count = first_diff_sector(old["img"], new["img"], 1, end)
    report["loader_range"] = {"sectors": [1, end - 1], "equal": first is None, "first_differing_sector": first,
                              "differing_sectors": count}
    parts = []
    new_parts = {p["number"]: p for p in new["partitions"]}
    for p in old["partitions"]:
        q = new_parts.get(p["number"])
        item = {"number": p["number"], "fs": p["fs"], "label": p.get("label", "")}
        if q is None:
            item["missing_in_new"] = True
        elif "files" in p and "files" in q and p["fs"][:3] == q["fs"][:3]:
            item["paths"] = [len(p["files"]), len(q["files"])]
            item.update(diff_files(p["files"], q["files"]))
        else:
            item["sha256"] = [p.get("sha256"), q.get("sha256")]
            item["equal"] = p.get("sha256") == q.get("sha256") and p.get("sha256") is not None
        parts.append(item)
    for n in sorted(set(new_parts) - {p["number"] for p in old["partitions"]}):
        parts.append({"number": n, "fs": new_parts[n]["fs"], "missing_in_old": True})
    report["partitions"] = parts
    tail_a = range_sha256(old["img"], old["last_end"] * SECTOR, old["size"])
    tail_b = range_sha256(new["img"], new["last_end"] * SECTOR, new["size"])
    report["after_last_partition"] = {"bytes": [old["size"] - old["last_end"] * SECTOR,
                                                new["size"] - new["last_end"] * SECTOR],
                                      "equal": tail_a == tail_b}
    return report


# ------------------------------------------------------------------ expect ---

def read_expect(path: str) -> dict:
    """{"words": set, "paths": [(namespace, pattern)]} from an --expect file."""
    words, paths = set(), []
    with open(path, encoding="utf-8") as fh:
        for number, raw in enumerate(fh, 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            if line in WORDS:
                words.add(line)
                continue
            space, sep, pattern = line.partition(":")
            if not sep:
                space, pattern = "root", line
            space = space.strip().lower()
            pattern = pattern.strip()
            if not pattern.startswith("/") or not (space in ("root", "boot") or
                                                   (space[:1] == "p" and space[1:].isdigit())):
                raise CompareError(f"{path}:{number}: not a word ({', '.join(WORDS)}), a /path, "
                                   f"boot:/path, root:/path or pN:/path: {line!r}")
            paths.append((space, pattern))
    return {"words": words, "paths": paths}


def namespaces(report: dict) -> dict:
    """{partition number: set of the expect namespaces that name it}."""
    names = {}
    fat = [p["number"] for p in report["partitions"] if p["fs"].startswith("fat")]
    ext = [p["number"] for p in report["partitions"] if p["fs"].startswith("ext")]
    for p in report["partitions"]:
        names[p["number"]] = {f"p{p['number']}"}
    if fat:
        names[fat[0]].add("boot")
    if ext:
        names[ext[0]].add("root")
    return names


def judge(report: dict, expect: dict) -> dict:
    """Splits every difference into allowed and not expected; names listed items that did not differ."""
    words, patterns = expect["words"], expect["paths"]
    if "build-id" in words:
        patterns = patterns + [("root", path) for path in BUILD_ID_PATHS]
    used = set()
    unexpected = []

    def allowed(spaces, path, fat):
        hit = False
        for i, (space, pattern) in enumerate(patterns):
            # FAT names have no case (and the reader shows a short name such as EXTLINUX in capitals).
            matched = fnmatch.fnmatchcase(path.lower(), pattern.lower()) if fat else fnmatch.fnmatchcase(path, pattern)
            if space in spaces and matched:
                used.add(i)
                hit = True
        return hit

    if not report["size_equal"]:
        unexpected.append("image size")
    for region, (lo, hi) in sorted(report["mbr"]["regions"].items()):
        if region == "disk signature" and "disk-signature" in words:
            continue
        unexpected.append(f"MBR {region}, bytes {lo}-{hi}")
    if not report["partition_table"]["equal"]:
        unexpected.append("partition table")
    if not report["loader_range"]["equal"] and "loader" not in words:
        unexpected.append(f"range before the first partition, from sector "
                          f"{report['loader_range']['first_differing_sector']}")
    names = namespaces(report)
    for p in report["partitions"]:
        tag = f"p{p['number']}"
        if p.get("missing_in_new") or p.get("missing_in_old"):
            unexpected.append(f"{tag}: in one image only")
            continue
        if "paths" not in p:
            if not p.get("equal"):
                unexpected.append(f"{tag}: content")
            continue
        fat = p["fs"].startswith("fat")
        for kind in ("added", "removed"):
            for path in p[kind]:
                if not allowed(names[p["number"]], path, fat):
                    unexpected.append(f"{tag}:{path} {kind}")
        for item in p["changed"]:
            if not allowed(names[p["number"]], item["path"], fat):
                unexpected.append(f"{tag}:{item['path']} changed ({', '.join(item['fields'])})")
    if not report["after_last_partition"]["equal"]:
        unexpected.append("bytes after the last partition")
    listed = len(expect["paths"])
    unused = [f"{space}:{pattern}" for i, (space, pattern) in enumerate(patterns[:listed]) if i not in used]
    if "build-id" in words and not used & set(range(listed, len(patterns))):
        unused.append(f"root:{BUILD_ID_PATHS[0]}")
    if "disk-signature" in words and "disk signature" not in report["mbr"]["regions"]:
        unused.append("disk-signature")
    if "loader" in words and report["loader_range"]["equal"]:
        unused.append("loader")
    return {"not_expected": unexpected, "listed_but_the_same": unused}


def differs(report: dict) -> bool:
    if not report["size_equal"] or report["mbr"]["differing_bytes"] or not report["partition_table"]["equal"]:
        return True
    if not report["loader_range"]["equal"] or not report["after_last_partition"]["equal"]:
        return True
    for p in report["partitions"]:
        if p.get("missing_in_new") or p.get("missing_in_old"):
            return True
        if "paths" in p and (p["added"] or p["removed"] or p["changed"]):
            return True
        if "paths" not in p and not p.get("equal"):
            return True
    return False


# ------------------------------------------------------------------ output ---

def short(value) -> str:
    if isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value):
        return value[:12]
    return str(value)


def render(report: dict) -> str:
    out = [f"compare_images {report['tool_version']}",
           f"old: {report['old']['path']} ({report['old']['size']} bytes)",
           f"new: {report['new']['path']} ({report['new']['size']} bytes)"]
    out.append("image size: " + ("equal" if report["size_equal"] else "DIFFERS"))
    mbr = report["mbr"]
    if not mbr["differing_bytes"]:
        out.append("MBR: equal")
    else:
        for region, (lo, hi) in sorted(mbr["regions"].items()):
            extra = ""
            if region == "disk signature":
                extra = f" (0x{mbr['disk_signature'][0]} -> 0x{mbr['disk_signature'][1]})"
            n = sum(1 for i in mbr["differing_bytes"] if mbr_region(i) == region)
            out.append(f"MBR: {region} differs, {n} bytes in {lo}-{hi}{extra}")
    pt = report["partition_table"]
    out.append("partition table: " + ("equal" if pt["equal"] else "DIFFERS"))
    for side in ("old", "new") if not pt["equal"] else ("old",):
        for p in pt[side]:
            out.append(f"  {side if not pt['equal'] else ''}{' ' if not pt['equal'] else ''}p{p['number']} "
                       f"type {p['type_id']} start {p['start']} sectors {p['sectors']} {p['fs']}".rstrip())
    lr = report["loader_range"]
    if lr["equal"]:
        out.append(f"before the first partition (sectors {lr['sectors'][0]}-{lr['sectors'][1]}): equal")
    else:
        out.append(f"before the first partition (sectors {lr['sectors'][0]}-{lr['sectors'][1]}): DIFFERS from "
                   f"sector {lr['first_differing_sector']}, {lr['differing_sectors']} sectors")
    for p in report["partitions"]:
        head = f"p{p['number']} {p['fs']}" + (f" {p['label']}" if p.get("label") else "")
        if p.get("missing_in_new"):
            out.append(f"{head}: not in the new image")
            continue
        if p.get("missing_in_old"):
            out.append(f"{head}: not in the old image")
            continue
        if "paths" not in p:
            out.append(f"{head}: " + ("equal" if p["equal"] else "DIFFERS") + " (whole partition)")
            continue
        same = not (p["added"] or p["removed"] or p["changed"])
        out.append(f"{head}: {p['paths'][0]} -> {p['paths'][1]} paths, " +
                   ("equal" if same else f"{len(p['added'])} added, {len(p['removed'])} removed, "
                                         f"{len(p['changed'])} changed"))
        for path in p["added"]:
            out.append(f"  added   {path}")
        for path in p["removed"]:
            out.append(f"  removed {path}")
        for item in p["changed"]:
            fields = "; ".join(f"{k} {short(a)} -> {short(b)}" for k, (a, b) in item["fields"].items())
            out.append(f"  changed {item['path']}: {fields}")
    tail = report["after_last_partition"]
    if tail["bytes"] == [0, 0]:
        out.append("after the last partition: nothing")
    else:
        out.append(f"after the last partition ({tail['bytes'][0]} -> {tail['bytes'][1]} bytes): "
                   + ("equal" if tail["equal"] else "DIFFERS"))
    if "expect" in report:
        ex = report["expect"]
        if ex["not_expected"]:
            out.append(f"NOT EXPECTED ({len(ex['not_expected'])}):")
            out += [f"  {line}" for line in ex["not_expected"]]
        else:
            out.append("expected: every difference is listed in the --expect file")
        for line in ex["listed_but_the_same"]:
            out.append(f"note: listed but the same: {line}")
    else:
        out.append("result: " + ("the images differ" if differs(report) else "identical"))
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Compare two PaperPlane images file by file.")
    parser.add_argument("old")
    parser.add_argument("new")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--expect", metavar="FILE", help="what may differ; anything else makes the exit status 1")
    args = parser.parse_args(argv)
    try:
        expect = read_expect(args.expect) if args.expect else None
        old = read_image(args.old)
        try:
            new = read_image(args.new)
            try:
                report = compare(old, new)
            finally:
                new["img"].close()
        finally:
            old["img"].close()
    except (ii.Refusal, CompareError, OSError) as exc:
        print(f"compare_images: {exc}", file=sys.stderr)
        return 2
    if expect is not None:
        report["expect"] = judge(report, expect)
        bad = bool(report["expect"]["not_expected"])
    else:
        bad = differs(report)
    if args.json:
        print(json.dumps(report, indent=1, sort_keys=True))
    else:
        sys.stdout.write(render(report))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
