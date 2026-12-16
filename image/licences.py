"""Licence notices on the root that come from the Debian sets: each Debian package the root takes files from keeps its
own copyright file, at Debian's place /usr/share/doc/<package>/copyright.

tools/fetch_debian_set.sh copies each package's usr/share/doc/<package>/copyright out of its pinned .deb into the
folder copyright/<package>/ beside the set's tree (root/), and records its size and SHA-256 in the set's manifest
("copyright"). Here every package of a set the root takes (the games libraries with glvnd, Bluetooth's, the Ports
libraries) brings that file, checked against the record; a package in two sets must bring the same bytes. The build
id covers them (root.identify). PaperPlane's own notices file for everything else on the card,
/usr/share/doc/paperplane/LICENSES, is a file of system/ (tools/licences.py).

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import os
import re

from image import common
from image.games import read_json

BuildError = common.BuildError
DOC_DIR = "usr/share/doc"
PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9.+-]*")


def debian_sets(games_in, bt_in, ports, repo_root: str, bt_audio=None) -> list:
    """(manifest, tree folder) of every Debian set this root takes, in staging order: the games libraries and glvnd,
    Bluetooth's libraries, the Ports libraries, the Bluetooth audio test's libraries."""
    sets = []
    if games_in:
        libs = games_in["libs"]
        sets.append((libs["manifest"], libs["dir"]))
        if libs.get("glvnd"):
            sets.append((libs["glvnd"]["manifest"], os.path.join(repo_root, libs["glvnd"]["dir"])))
    if bt_in:
        sets.append((bt_in["libs"]["manifest"], bt_in["libs"]["dir"]))
    if ports:
        sets.append((ports["libs"]["manifest"], ports["libs"]["dir"]))
    if bt_audio:
        sets.append((bt_audio["libs"]["manifest"], bt_audio["libs"]["dir"]))
    return sets


def load_debian_copyrights(sets: list, repo_root: str = None) -> dict:
    """{package: {"data", "sha256", "bytes", "from"}} for every package with a copyright record in the sets' manifests,
    read from copyright/<package>/copyright beside each tree and checked against the record."""
    out = {}
    for rel, tree in sets:
        record, _ = read_json(rel, "copyright files", repo_root)
        folder = os.path.join(os.path.dirname(os.path.normpath(tree)), "copyright")
        for package in record.get("packages") or []:
            name, want = package.get("name"), package.get("copyright")
            if want is None:
                continue
            if not (isinstance(name, str) and PACKAGE_NAME.fullmatch(name)):
                raise BuildError(f"copyright files: {rel}: package name {name!r} is not a Debian package name")
            path = os.path.join(folder, name, "copyright")
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
            except OSError as exc:
                raise BuildError(f"copyright files: {rel}: {name}: cannot read {path} ({exc}); its set's "
                                 "tools/fetch_debian_set.sh run writes it")
            digest = common.sha256_bytes(data)
            if (len(data), digest) != (want.get("size"), want.get("sha256")):
                raise BuildError(f"copyright files: {path} is not the file {rel} records for {name}")
            if name in out and out[name]["sha256"] != digest:
                raise BuildError(f"copyright files: {name}'s copyright differs between {out[name]['from']} and {rel}")
            out.setdefault(name, {"data": data, "sha256": digest, "bytes": len(data), "from": rel})
    return out


def stage_debian_copyrights(stage: str, copyrights: dict) -> dict:
    """Writes each package's copyright file at /usr/share/doc/<package>/copyright (0644). Refused when a file is there
    already. Returns {path: {"sha256", "bytes", "from"}} and the total."""
    files = {}
    for name, item in sorted(copyrights.items()):
        rel = f"{DOC_DIR}/{name}/copyright"
        target = os.path.join(stage, *rel.split("/"))
        if os.path.lexists(target):
            raise BuildError(f"/{rel} is on the root before the copyright files: only the builder writes it")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(item["data"])
        os.chmod(target, 0o644)
        files["/" + rel] = {"sha256": item["sha256"], "bytes": item["bytes"], "from": item["from"]}
    return {"files": files, "bytes": sum(f["bytes"] for f in files.values())}
