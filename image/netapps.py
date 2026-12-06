"""Tailscale and Syncthing on a Linux 7.2 root with Wi-Fi: their upstream static programs, each read as data from its
pinned release tarball (the download cache) and checked against every kernel of the image, and tun.ko, the kernel's
TUN driver for Tailscale, in each kernel's module tree (games.load_module_trees, the "netapps" set). Their services
are system/'s ppts, ppsync and ppnet, on every root; without these files they say unavailable.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import os
import re
import tarfile

from image import common
from image.wireless import check_static_program

BuildError = common.BuildError
sha256_bytes = common.sha256_bytes
_inside = common.inside

NETAPPS_KEY = "netapps"
# Where each program goes on the root (mode 0755). The services name these paths.
BINARIES = {"tailscaled": "usr/sbin/tailscaled", "tailscale": "usr/sbin/tailscale", "syncthing": "usr/sbin/syncthing"}
# The module each kernel build's set loads (ppts, with BusyBox's modprobe, at Tailscale's first start).
MODULE_LOAD = ("tun",)
HEX64 = re.compile(r"[0-9a-f]{64}")


def load_pins(pins: dict, where: str) -> dict:
    """The pins' netapps section: binaries {name: {package, file (the release tarball, one of the package's files),
    member (its path in the tarball), installed_as, sha256, bytes}} for every name of BINARIES, and modules
    {<games.modules build>: {path.ko: sha256}} (the build's names as games.modules has them)."""
    item = pins.get(NETAPPS_KEY)
    if not isinstance(item, dict) or not isinstance(item.get("binaries"), dict) or \
            not isinstance(item.get("modules"), dict):
        raise BuildError(f"{where}: {NETAPPS_KEY} needs binaries and modules")
    binaries = item["binaries"]
    if set(binaries) - {"comment"} != set(BINARIES):
        raise BuildError(f"{where}: {NETAPPS_KEY}.binaries must name {', '.join(sorted(BINARIES))}")
    for name, path in BINARIES.items():
        b = binaries[name]
        if not (isinstance(b, dict) and isinstance(b.get("package"), str) and isinstance(b.get("file"), str)
                and _inside(b.get("member")) and b.get("installed_as") == "/" + path
                and HEX64.fullmatch(str(b.get("sha256"))) and isinstance(b.get("bytes"), int)):
            raise BuildError(f"{where}: {NETAPPS_KEY}.binaries.{name} needs package, file, member, installed_as "
                             f"/{path}, sha256 and bytes")
    modules = {b: f for b, f in item["modules"].items() if b != "comment"}
    for build, files in modules.items():
        if not isinstance(files, dict) or not files or not all(
                _inside(p) and p.endswith(".ko") and HEX64.fullmatch(str(s)) for p, s in files.items()):
            raise BuildError(f"{where}: {NETAPPS_KEY}.modules.{build}: {{path.ko: sha256}}")
        if sorted(os.path.basename(p)[:-3] for p in files) != sorted(MODULE_LOAD):
            raise BuildError(f"{where}: {NETAPPS_KEY}.modules.{build} must be {', '.join(MODULE_LOAD)} alone")
    return {"binaries": {n: binaries[n] for n in BINARIES}, "modules": modules}


def read_member(archive: str, member: str, label: str) -> bytes:
    """One regular file of a gzip tarball, read as data (nothing is extracted or run)."""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            info = tar.getmember(member)
            if not info.isreg():
                raise BuildError(f"{label}: {member} is not a file in the tarball")
            return tar.extractfile(info).read()
    except KeyError:
        raise BuildError(f"{label}: the tarball has no {member}") from None
    except (OSError, tarfile.TarError) as exc:
        raise BuildError(f"{label}: cannot read the tarball: {exc}") from None


def read_binaries(netapps: dict, kernels: dict, repo_root: str = None) -> dict:
    """Each program from its tarball in the download cache, checked against its pin (sha256 and bytes) and as a
    static AArch64 program every kernel of the image runs (wireless.check_static_program)."""
    out, tarballs = {}, {}
    for name, pin in netapps["binaries"].items():
        label = f"{NETAPPS_KEY}: {pin['package']} {pin['member']}"
        key = (pin["package"], pin["file"])
        if key not in tarballs:
            tarballs[key] = common.pinned_file(repo_root or common.REPO_ROOT,
                                               {"package": pin["package"], "file": pin["file"]})
        data = read_member(tarballs[key], pin["member"], label)
        if sha256_bytes(data) != pin["sha256"] or len(data) != pin["bytes"]:
            raise BuildError(f"{label} is {sha256_bytes(data)[:12]} ({len(data)} bytes), pinned {pin['sha256'][:12]} "
                             f"({pin['bytes']} bytes)")
        out[name] = {"data": data, "sha256": pin["sha256"], "bytes": len(data),
                     "from": f"{pin['package']} {pin['file']}", "member": pin["member"], "path": BINARIES[name],
                     "report": check_static_program(data, label, kernels)}
    return out


def stage_netapps(stage: str, binaries: dict, trees: dict) -> dict:
    """Writes the programs (0755); the module trees, with tun.ko, are staged with the games files. Refused: any of the
    programs' paths already on the root. Returns the report."""
    for item in binaries.values():
        if os.path.lexists(os.path.join(stage, *item["path"].split("/"))):
            raise BuildError(f"/{item['path']} is on the root before the network services' files: only the builder "
                             "writes it")
    report = {"binaries": {}, "modules": {u: t["sets"].get(NETAPPS_KEY) for u, t in sorted(trees.items())},
              "load": "ppts loads tun with BusyBox's modprobe at Tailscale's first start; nothing at boot"}
    for name, item in sorted(binaries.items()):
        target = os.path.join(stage, *item["path"].split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(item["data"])
        os.chmod(target, 0o755)
        report["binaries"]["/" + item["path"]] = {"sha256": item["sha256"], "bytes": item["bytes"],
                                                  "from": item["from"], "member": item["member"], "mode": "0755",
                                                  "check": item["report"]}
    return report
