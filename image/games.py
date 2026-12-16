"""A Linux 7.2 root's shared parts: what every family that builds a games root stages and checks alike.

The pinned Debian library set, glvnd, Mesa's run-time files, the module trees under /lib/modules/<release>/, the ELF
load check of every dynamic program, the root's room check and the start-up path check. image/root.py passes the
pins file name (where, for messages) and the repository root (repo_root); nothing here reads a device's files.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import json
import os
import re
import struct
import tarfile

from image import common

BuildError = common.BuildError
elf_deps = common.elf_deps
sha256_bytes = common.sha256_bytes
_inside = common.inside
# A kernel build's name (games.modules.<build>.load, a module name) and the pins file named in messages by default.
ENTRY_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
PINS = "the pins"

# The small start-up BusyBox (manifest busybox_boot): on the root at this path, mode
# 0755, no links. The full one stays at /bin/busybox with its links (common.stage_rootfs).
BUSYBOX_BOOT_PATH = "bin/busybox-boot"
BUSYBOX_FULL_PATH = "bin/busybox"
# The start-up path, in the order the kernel and the scripts run it: /init (the kernel, init=/init),
# boot.sh (by init, by path), then the frontend's start.sh (boot.sh, setsid "$FRONTEND_DIR/start.sh").
STARTUP_SCRIPTS = ("init", "lib/paperplane/boot.sh")
FRONTEND_START = "start.sh"
# "/bin/busybox-boot <applet>": the applet word after the absolute path (a #! line or a command).
BB_BOOT_CALL = re.compile(r"(?<![\w./-])/bin/busybox-boot[ \t]+([^\s;&|()<>'\"`$]+)")
BB_FULL_CALL = re.compile(r"(?<![\w./-])/bin/busybox[ \t]+([^\s;&|()<>'\"`$]+)")
SYMLINK_HOPS = 16


def check_no_libraries(stage: str) -> dict:
    """No libraries: every ELF on the root must be static AArch64. Returns {path: sha256}."""
    found, problems = {}, []
    root = common.StageRoot(stage)
    for path in root.files():
        blob = root.read(path)
        if blob[:4] != b"\x7fELF":
            continue
        info = elf_deps.parse_elf(blob)
        if info.get("machine") != "AArch64":
            problems.append(f"{path} is not AArch64")
        elif info.get("interp") or info.get("needed"):
            problems.append(f"{path} needs {info.get('interp') or ''} {' '.join(info.get('needed') or [])}".rstrip())
        found[path] = sha256_bytes(blob)
    if problems:
        raise BuildError("these images have no libraries, so every program must be static AArch64: "
                         + "; ".join(problems))
    return found


# ----------------------------------------------------------------- games ---
# Games: with --libs DIR the root gets the pinned library set, Mesa's run-time files and the kernel's GPU modules,
# and the frontend's programs may be dynamic. Without --libs nothing here runs and the image has no libraries
# (check_no_libraries).

# glibc 2.41's default search path for aarch64, in order, with no ld.so.cache (`ld.so --help` of this glibc,
# "Search path"). The builder resolves with exactly this path.
GAMES_SEARCH_PATH = ("lib/aarch64-linux-gnu", "usr/lib/aarch64-linux-gnu", "lib", "usr/lib")
GAMES_INTERPRETER = "/lib/ld-linux-aarch64.so.1"
# Paths only the builder writes when games are on: the library folder, ALSA's data, the modules and
# the loader's two links. A frontend or overlay file there is refused.
GAMES_LIB_DIR = "usr/lib/aarch64-linux-gnu"
# glvnd's EGL vendor folder: Mesa's 50_mesa.json, which glvnd's libEGL.so.1 reads to find libEGL_mesa.so.0.
GLVND_VENDOR_DIR = "usr/share/glvnd/egl_vendor.d"
GAMES_OWNED_PREFIXES = (GAMES_LIB_DIR + "/", "usr/share/alsa/", "lib/modules/", "lib/aarch64-linux-gnu/",
                        GLVND_VENDOR_DIR + "/")
GAMES_OWNED_FILES = ("lib/ld-linux-aarch64.so.1", "usr/lib/ld-linux-aarch64.so.1")
MODULES_ROOT = "lib/modules"
MODULES_DEP = "modules.dep"
MODULES_LIST_FILE = common.MODULES_LIST_CONF   # boot.sh's list, loaded before the menu: stays empty
# The modules boot.sh loads before the frontend: none (the menu loads panfrost after its first frame, ppwifi
# the Wi-Fi modules when asked). The builder writes the list from this (common.write_modules_list), not from an
# overlay file.
MODULES_BEFORE_FRAME = ()
VERMAGIC = re.compile(rb"(?:^|\0)vermagic=([^\0]*)")
# ELF dynamic tags and symbol fields (the ELF gABI and the GNU versioning extension).
DT_NEEDED, DT_STRTAB, DT_SYMTAB, DT_SYMENT, DT_SONAME, DT_RPATH, DT_RUNPATH = 1, 5, 6, 11, 14, 15, 29
DT_HASH, DT_GNU_HASH, DT_VERSYM = 4, 0x6ffffef5, 0x6ffffff0
DT_VERDEF, DT_VERDEFNUM, DT_VERNEED, DT_VERNEEDNUM = 0x6ffffffc, 0x6ffffffd, 0x6ffffffe, 0x6fffffff
STB_WEAK = 2
VER_FLG_WEAK = 2
VERSYM_HIDDEN = 0x8000
EM_AARCH64 = 183


def load_games_pins(pins: dict, where: str = PINS) -> dict:
    """The manifest's games section: libs {manifest, default_dir}, mesa {manifest, default_dir,
    device_files}, modules {<kernel build>: {archive, archive_sha256, kernel_raw, uname_r, vermagic,
    load, files}}; optional glvnd {manifest, default_dir} (glvnd's run-time libraries, a set of their own
    beside the library set). A module build may name more sets the menu loads after its first frame (such as the
    RK3326's sound and DDR rate drivers): sets {name: {load: [module names], files: {path.ko: sha256}, why}}, each
    set's files exactly the modules.dep closure of its load names (load_module_tree)."""
    games = pins.get("games")
    if not isinstance(games, dict) or not all(isinstance(games.get(k), dict) for k in ("libs", "mesa", "modules")):
        raise BuildError(f"{where}: games needs libs, mesa and modules")
    if "glvnd" in games and not isinstance(games["glvnd"], dict):
        raise BuildError(f"{where}: games needs libs, mesa and modules")
    for key in ("libs", "mesa") + (("glvnd",) if "glvnd" in games else ()):
        item = games[key]
        if not (_inside(item.get("manifest")) and _inside(item.get("default_dir"))):
            raise BuildError(f"{where}: games.{key} needs manifest and default_dir inside the repository")
    files = games["mesa"].get("device_files")
    if not (isinstance(files, list) and files and all(_inside(f) for f in files)):
        raise BuildError(f"{where}: games.mesa.device_files must list the run-time files")
    for build, item in games["modules"].items():
        keys = {"archive", "archive_sha256", "kernel_raw", "uname_r", "vermagic", "load", "files", "evidence"}
        if isinstance(item, dict) and "hdmi_audio" in item:
            keys = keys | {"hdmi_audio"}
            audio = item["hdmi_audio"]
            if not isinstance(audio, dict) or set(audio) != {"order", "files", "evidence"} or \
                    not isinstance(audio["order"], list) or not isinstance(audio["files"], dict) or \
                    not audio["order"] or len(set(audio["order"])) != len(audio["order"]) or \
                    set(audio["order"]) != set(audio["files"]) or \
                    not all(_inside(p) and p.endswith(".ko") and re.fullmatch(r"[0-9a-f]{64}", str(sha))
                            for p, sha in audio["files"].items()):
                raise BuildError(f"{where}: games.modules.{build}.hdmi_audio: order [path.ko, ...] (each once), "
                                 "files {path.ko: sha256} with the same paths, evidence")
        if isinstance(item, dict) and "sets" in item:
            keys = keys | {"sets"}
            named = item["sets"]
            if not isinstance(named, dict) or not named or not all(
                    re.fullmatch(r"[a-z][a-z0-9_]{0,23}", str(name)) and name not in ("gpu", "wifi", "bt", "ports",
                                                                                       "hdmi_audio")
                    and isinstance(one, dict) and set(one) == {"load", "files", "why"}
                    and isinstance(one["load"], list) and one["load"]
                    and all(isinstance(m, str) and common.MODULE_NAME.fullmatch(m) for m in one["load"])
                    and isinstance(one["files"], dict) and one["files"]
                    and all(_inside(p) and p.endswith(".ko") and re.fullmatch(r"[0-9a-f]{64}", str(sha))
                            for p, sha in one["files"].items())
                    for name, one in named.items()):
                raise BuildError(f"{where}: games.modules.{build}.sets: {{name: {{load: [module names], files "
                                 "{path.ko: sha256}, why}}}, a name of its own (not gpu, wifi, bt, ports, hdmi_audio)")
        if not isinstance(item, dict) or set(item) != keys or not isinstance(item["files"], dict) or \
                not item["files"] or not all(_inside(p) and p.endswith(".ko") and re.fullmatch(r"[0-9a-f]{64}", str(s))
                                             for p, s in item["files"].items()) or \
                not re.fullmatch(r"[0-9a-f]{64}", str(item["archive_sha256"])) or \
                not (_inside(item["archive"]) and _inside(item["kernel_raw"])) or \
                str(item["vermagic"]).split(" ")[0] != item["uname_r"] or \
                not ENTRY_NAME.fullmatch(str(item["load"])):
            raise BuildError(f"{where}: games.modules.{build}: {sorted(keys)}, files {{path.ko: sha256}}, "
                             "the vermagic starting with uname_r")
    return games


def read_json(rel: str, what: str, repo_root: str = None) -> tuple:
    """(record, SHA-256 of its bytes) of a JSON file of the repository (repo_root, default common.REPO_ROOT)."""
    path = os.path.join(repo_root or common.REPO_ROOT, rel)
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        record = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise BuildError(f"{what}: cannot read {rel}: {exc}")
    # A record with a lock (locks/<rel>) is read merged; its hash is then the merged record's.
    root = repo_root or common.REPO_ROOT
    if os.path.isfile(os.path.join(root, common.locks.lock_path(rel))):
        record = common.read_locked_doc(root, rel, record)
        raw = json.dumps(record, sort_keys=True).encode()
    return record, sha256_bytes(raw)


def read_tree(root: str, what: str) -> dict:
    """A folder as {rel: {"data", "mode"} or {"link"}}, links not followed; the host's own files (locks.HOST_FILES) skipped; any
    other kind of file refused."""
    if not os.path.isdir(root):
        raise BuildError(f"{what}: {root} is not a folder")
    found = {}
    for base, dirs, names in os.walk(root):
        dirs.sort()
        for name in sorted(dirs + names):
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if name in common.locks.HOST_FILES:
                continue
            if os.path.islink(full):
                found[rel] = {"link": os.readlink(full)}
                if name in dirs:
                    dirs.remove(name)
            elif os.path.isdir(full):
                continue
            elif os.path.isfile(full):
                with open(full, "rb") as fh:
                    found[rel] = {"data": fh.read(), "mode": os.stat(full).st_mode & 0o777}
            else:
                raise BuildError(f"{what}: {rel} is neither a file nor a link")
    return found


def check_tree_against(tree: dict, files: dict, links: dict, what: str, where: str) -> None:
    """Every file of the tree has its pinned size and SHA-256, every link its pinned target, and
    nothing is missing or extra."""
    problems = []
    for rel in sorted(set(tree) - set(files) - set(links)):
        problems.append(f"{rel} is not in {where}")
    for rel in sorted((set(files) | set(links)) - set(tree)):
        problems.append(f"{rel} is missing")
    for rel, (size, sha) in sorted(files.items()):
        item = tree.get(rel)
        if item is None:
            continue
        if "link" in item:
            problems.append(f"{rel} is a link, {where} has a file")
        elif len(item["data"]) != size or sha256_bytes(item["data"]) != sha:
            problems.append(f"{rel} is {sha256_bytes(item['data'])[:12]} ({len(item['data'])} bytes), "
                            f"{where} pins {sha[:12]} ({size} bytes)")
    for rel, target in sorted(links.items()):
        item = tree.get(rel)
        if item is not None and item.get("link") != target:
            problems.append(f"{rel} is not the link -> {target} that {where} names")
    if problems:
        raise BuildError(f"{what}: " + "; ".join(problems[:12]) +
                         (f"; and {len(problems) - 12} more" if len(problems) > 12 else ""))


def load_games_libs(libs_dir: str, games: dict, repo_root: str = None) -> dict:
    """The library set (--libs DIR) checked against its manifest (packages/debian-sets/games-libs.json): each package's
    files (path, size, sha256, mode; or link) and added_links. Returns {files, manifest, manifest_sha256, dir}:
    files {rel: {"data", "mode"} or {"link"}} with the pinned modes. With games.glvnd, glvnd's run-time
    libraries (its default_dir, checked the same way against their own manifest) join the set: Mesa is built with
    glvnd, so RetroArch's libEGL.so.1 and libGLESv2.so.2 are glvnd's. They have a manifest of their own because the
    V4's and the R36S's pins name packages/debian-sets/games-libs.json by its packages' hash (their roots take their glibc
    set from it), which must not change. A path in both sets is refused."""
    out = load_lib_set(libs_dir, games["libs"]["manifest"])
    if "glvnd" in games:
        glvnd = load_lib_set(os.path.join(repo_root or common.REPO_ROOT, games["glvnd"]["default_dir"]),
                             games["glvnd"]["manifest"])
        both = sorted(set(out["files"]) & set(glvnd["files"]))
        if both:
            raise BuildError(f"libs: {both[:4]} are in both {out['manifest']} and {glvnd['manifest']}")
        out["files"].update(glvnd["files"])
        out["glvnd"] = {"manifest": glvnd["manifest"], "manifest_sha256": glvnd["manifest_sha256"],
                        "dir": games["glvnd"]["default_dir"]}
    return out


def load_lib_set(libs_dir: str, rel: str) -> dict:
    """One library set of the games (load_games_libs): its tree checked whole against its manifest."""
    record, digest = read_json(rel, "libs")
    files, links, modes = {}, {}, {}
    for package in record.get("packages") or []:
        for item in package.get("files") or []:
            path = item.get("path")
            if not _inside(path):
                raise BuildError(f"libs: {rel}: {package.get('name')}: a file without a usable path")
            if "link" in item:
                links[path] = item["link"]
            else:
                files[path] = (item["size"], item["sha256"])
                modes[path] = int(item.get("mode", "0o644"), 8)
    for item in record.get("added_links") or []:
        links[item["path"]] = item["target"]
    if not files:
        raise BuildError(f"libs: {rel} pins no files")
    tree = read_tree(libs_dir, "libs")
    check_tree_against(tree, files, links, "libs", rel)
    for path, mode in modes.items():
        if mode & ~0o755:
            raise BuildError(f"libs: {rel}: {path} has mode {oct(mode)}")
    out = {p: ({"link": t["link"]} if "link" in t else {"data": t["data"], "mode": modes[p]})
           for p, t in tree.items()}
    for path in out:
        if not (path.startswith(GAMES_OWNED_PREFIXES) or path in GAMES_OWNED_FILES):
            raise BuildError(f"libs: {path} is outside the library paths {GAMES_OWNED_PREFIXES + GAMES_OWNED_FILES}")
    return {"files": out, "manifest": rel, "manifest_sha256": digest, "dir": libs_dir}


def load_games_mesa(mesa_dir: str, games: dict) -> dict:
    """Mesa's install tree (--mesa DIR) checked whole against its build manifest (packages/mesa/pins.json: install.files,
    install.links); then only the run-time files (games.mesa.device_files) and the links named by
    their DT_SONAME go on the card, 0644."""
    rel = games["mesa"]["manifest"]
    record, digest = read_json(rel, "mesa")
    install = record.get("install") or {}
    files = {i["path"]: (i["size"], i["sha256"]) for i in install.get("files") or []}
    links = {i["path"]: i["target"] for i in install.get("links") or []}
    tree = read_tree(mesa_dir, "mesa")
    check_tree_against(tree, files, links, "mesa", rel)
    out = {}
    for path in games["mesa"]["device_files"]:
        if path not in files:
            raise BuildError(f"mesa: {path} (games.mesa.device_files) is not in {rel}")
        if path.startswith(GLVND_VENDOR_DIR + "/") and path.endswith(".json") and path.count("/") == 4:
            try:
                vendor = json.loads(tree[path]["data"])
                library = vendor["ICD"]["library_path"]
            except (ValueError, KeyError, TypeError):
                raise BuildError(f"mesa: {path} is not a glvnd EGL vendor file")
            if "/" in library or f"{GAMES_LIB_DIR}/{library}" not in [l for l in links] + list(files):
                raise BuildError(f"mesa: {path} names {library!r}, which is not a library of {rel}")
            out[path] = {"data": tree[path]["data"], "mode": 0o644}
            continue
        if not path.startswith(GAMES_LIB_DIR + "/"):
            raise BuildError(f"mesa: {path} is outside {GAMES_LIB_DIR}")
        out[path] = {"data": tree[path]["data"], "mode": 0o644}
        info = elf_dynamic(out[path]["data"], path)
        soname = info["soname"]
        if soname and os.path.basename(path) != soname:
            link = f"{os.path.dirname(path)}/{soname}"
            if links.get(link) is None:
                raise BuildError(f"mesa: {path} has the soname {soname}, and {rel} has no link {link}")
            if follow_tree_link(links, link) != path:
                raise BuildError(f"mesa: {link} does not lead to {path} in {rel}")
            out[link] = {"link": os.path.basename(path)}
    return {"files": out, "manifest": rel, "manifest_sha256": digest}


def follow_tree_link(links: dict, rel: str):
    """Where a link of a tree leads (relative targets, inside the tree), or None."""
    for _hop in range(SYMLINK_HOPS):
        if rel not in links:
            return rel
        target = links[rel]
        if target.startswith("/"):
            return None
        rel = os.path.normpath(os.path.dirname(rel) + "/" + target).replace(os.sep, "/")
        if rel.startswith(".."):
            return None
    return None


def module_builds_for(kernels: dict, games: dict, pins: dict, where: str = PINS) -> dict:
    """The module set of each kernel of the image: the games.modules build whose kernel_raw pin
    (kernel.pins) is that kernel's raw Image. Kernels with the same raw Image (one build in two
    formats) share one. Returns {kernel name: build}. A card may hold kernels of different builds:
    each build gets its own /lib/modules/<uname_r>/ tree."""
    kpins = pins["kernel"].get("pins") or {}
    chosen = {}
    for name, k in kernels.items():
        raw_sha = k["report"].get("unpacked_sha256", k["report"]["sha256"])
        hits = [b for b, item in sorted(games["modules"].items()) if kpins.get(item["kernel_raw"]) == raw_sha]
        if not hits:
            raise BuildError(f"modules: {name} ({k['report']['banner']}) has no pinned module set in {where} "
                             "games.modules: modules of another kernel would not load (TRIM_UNUSED_KSYMS, MODVERSIONS)")
        chosen[name] = hits[0]
    unames = {}
    for build in sorted(set(chosen.values())):
        uname = games["modules"][build]["uname_r"]
        if uname in unames:
            raise BuildError(f"modules: the {unames[uname]} and {build} module sets both name /{MODULES_ROOT}/{uname}: "
                             "one folder per kernel release")
        unames[uname] = build
    return chosen


def module_closure(top: str, deps: dict, archive: str) -> set:
    """Every module path that top needs by modules.dep, top included."""
    closure, todo = set(), [top]
    while todo:
        mod = todo.pop()
        if mod in closure:
            continue
        if mod not in deps:
            raise BuildError(f"modules: {mod} is not in {archive}'s {MODULES_DEP}")
        closure.add(mod)
        todo.extend(deps[mod])
    return closure


def load_module_tree(kernel_dir: str, build: str, item: dict, kernels: dict, gpu: bool, wifi, bt=None,
                     ports=None, where: str = PINS, netapps=None, bt_audio=None) -> dict:
    """One /lib/modules/<uname_r>/ tree for the kernels of one build, from that build's pinned archive, checked
    against the kernels' banner and vermagic. Each module set must be exactly the dependency closure (modules.dep) of
    what loads. gpu: the GPU set (item's files: the closure of the module the menu loads; with sets, each named set's
    files the closure of its load names). wifi: None or {"order": [{name, path}], "files": {path: sha256}}: the
    closure of the last module (with "closure_of_all", of every module: a USB chip's host controller is no dependency
    of its driver), each module after its dependencies. bt: None or the same form with no single top module: every
    dependency in the set, before it. ports: None or {path: sha256}, loop and squashfs. netapps: None or {path: sha256},
    tun (Tailscale's TUN driver).
    Returns {build, uname_r, vermagic, files {rel: data}, dep_text, report, sets}."""
    uname, magic = item["uname_r"], item["vermagic"]
    for name, k in kernels.items():
        words = k["report"]["banner"].split()
        if len(words) < 3 or words[2] != uname:
            raise BuildError(f"modules: {name}'s banner names {words[2] if len(words) > 2 else None}, "
                             f"the {build} modules are for {uname}")
        if magic.encode() not in k["raw"]:
            raise BuildError(f"modules: {name} has no vermagic string {magic!r}: not the kernel these modules are for")
    path = os.path.join(kernel_dir, item["archive"])
    if not os.path.isfile(path):
        raise BuildError(f"modules: {path} is missing (tools/build_kernel.sh <chip> {build})")
    found = common.sha256_file(path)
    if found != item["archive_sha256"]:
        raise BuildError(f"modules: {path} is {found[:12]}, not the pinned {build} archive "
                         f"{item['archive_sha256'][:12]} ({where})")
    prefix = f"{MODULES_ROOT}/{uname}/"
    pinned = dict(item["files"]) if gpu else {}
    # The TV's sound: the audio hub's modules of a kernel that has them (h1), staged with the
    # GPU's so that the menu can load them at the first plug (BusyBox's modprobe, modules.dep); never loaded at boot.
    audio = item.get("hdmi_audio") if gpu else None
    for rel, sha in (audio["files"].items() if audio else ()):
        if pinned.get(rel, sha) != sha:
            raise BuildError(f"modules: {rel} is pinned twice for {build}, with different hashes")
        pinned[rel] = sha
    for extra in (wifi, bt):
        if extra is None:
            continue
        for rel, sha in extra["files"].items():
            if pinned.get(rel, sha) != sha:
                raise BuildError(f"modules: {rel} is pinned twice for {build}, with different hashes")
            pinned[rel] = sha
    named = item.get("sets", {}) if gpu else {}
    for rel, sha in [*(ports or {}).items(), *(netapps or {}).items(), *(bt_audio or {}).items(),
                     *((r, h) for one in named.values() for r, h in one["files"].items())]:
        if pinned.get(rel, sha) != sha:
            raise BuildError(f"modules: {rel} is pinned twice for {build}, with different hashes")
        pinned[rel] = sha
    files, report = {}, {}
    with tarfile.open(path, "r:gz") as archive:
        def member(rel):
            try:
                info = archive.getmember(prefix + rel)
            except KeyError:
                raise BuildError(f"modules: {item['archive']} has no {prefix + rel}")
            if not info.isreg():
                raise BuildError(f"modules: {prefix + rel} in {item['archive']} is not a file")
            return archive.extractfile(info).read()
        dep_lines = member(MODULES_DEP).decode("utf-8", "replace").splitlines()
        for rel, sha in sorted(pinned.items()):
            data = member(rel)
            if sha256_bytes(data) != sha:
                raise BuildError(f"modules: {rel} is {sha256_bytes(data)[:12]}, pinned {sha[:12]} ({where})")
            m = VERMAGIC.search(data)
            if not m or m.group(1).decode("utf-8", "replace") != magic:
                raise BuildError(f"modules: {rel} has vermagic {m and m.group(1).decode('utf-8', 'replace')!r}, "
                                 f"not {magic!r}: a module of another kernel")
            if data[:4] != b"\x7fELF" or struct.unpack_from("<H", data, 18)[0] != EM_AARCH64:
                raise BuildError(f"modules: {rel} is not an AArch64 ELF file")
            files[rel] = data
            report[f"/{prefix}{rel}"] = {"sha256": sha, "bytes": len(data), "vermagic": magic, "mode": "0644"}
    deps = {}
    for line in dep_lines:
        if ":" in line:
            mod, rest = line.split(":", 1)
            deps[mod.strip()] = rest.split()
    sets, staged = {}, set()
    if gpu:
        load = [r for r in item["files"] if os.path.basename(r) == item["load"] + ".ko"]
        if len(load) != 1:
            raise BuildError(f"modules: games.modules.{build}.load {item['load']} is not one of its files")
        closure = module_closure(load[0], deps, item["archive"])
        if closure != set(item["files"]):
            raise BuildError(f"modules: {item['load']} needs {sorted(closure)} by {MODULES_DEP}, the pins name "
                             f"{sorted(item['files'])}")
        sets["gpu"] = {"load": item["load"], "files": sorted(closure)}
        staged |= closure
    if audio:
        order = list(audio["order"])
        for i, rel in enumerate(order):
            late = [d for d in deps.get(rel, []) if d not in order[:i]]
            if rel not in deps or late:
                raise BuildError(f"modules: hdmi_audio's {rel} needs {late or 'an entry'} by {build}'s {MODULES_DEP}, "
                                 "not loaded before it in its order")
        sets["hdmi_audio"] = {"order": order, "files": sorted(order)}
        staged |= set(order)
    if wifi is not None:
        order = [m["path"] for m in wifi["order"]]
        if not order or set(order) != set(wifi["files"]):
            raise BuildError(f"modules: the wireless section's modules {sorted(order)} are not the files pinned for {build} "
                             f"{sorted(wifi['files'])} ({where} wireless.modules.{build})")
        tops = order if wifi.get("closure_of_all") else order[-1:]
        closure = set().union(*(module_closure(top, deps, item["archive"]) for top in tops))
        if closure != set(order):
            raise BuildError(f"modules: {', '.join(os.path.basename(t)[:-3] for t in tops)} need{'s' if len(tops) == 1 else ''} "
                             f"{sorted(closure)} by {MODULES_DEP}, the wireless section loads {sorted(order)}")
        names_before, paths_before = [], []
        for m in wifi["order"]:
            info = common.module_info(files[m["path"]])
            if info["name"] not in (None, m["name"]):
                raise BuildError(f"modules: {m['path']} is the module {info['name']!r}, the wireless section says {m['name']}")
            late = [d for d in deps.get(m["path"], []) if d not in paths_before]
            # modinfo's depends= names modules as their files are named ("udc-core"); the wireless section by module name.
            late += [d.replace("-", "_") for d in (info["depends"] or "").split(",")
                     if d and d.replace("-", "_") not in names_before]
            if late:
                raise BuildError(f"modules: {m['name']} needs {late}, which the wireless section does not load before it "
                                 f"({build}'s {MODULES_DEP} and its depends=)")
            names_before.append(m["name"])
            paths_before.append(m["path"])
        sets["wifi"] = {"order": order, "files": sorted(closure)}
        staged |= closure
    if bt is not None:
        order = [m["path"] for m in bt["order"]]
        if not order or set(order) != set(bt["files"]):
            raise BuildError(f"modules: the wireless section's bluetooth modules {sorted(order)} are not the files pinned for "
                             f"{build} {sorted(bt['files'])} ({where} bluetooth.modules.{build})")
        names_before, paths_before = [], []
        for m in bt["order"]:
            info = common.module_info(files[m["path"]])
            if info["name"] not in (None, m["name"]):
                raise BuildError(f"modules: {m['path']} is the module {info['name']!r}, the wireless section says {m['name']}")
            late = [d for d in deps.get(m["path"], []) if d not in paths_before]
            late += [d.replace("-", "_") for d in (info["depends"] or "").split(",")
                     if d and d.replace("-", "_") not in names_before]
            if late:
                raise BuildError(f"modules: {m['name']} needs {late}, which the bluetooth modules do not load before it "
                                 f"({build}'s {MODULES_DEP} and its depends=)")
            names_before.append(m["name"])
            paths_before.append(m["path"])
        sets["bt"] = {"order": order, "files": sorted(order)}
        staged |= set(order)
    if ports is not None:
        closure = set()
        for rel in ports:
            closure |= module_closure(rel, deps, item["archive"])
        if closure != set(ports):
            raise BuildError(f"modules: the Ports modules need {sorted(closure)} by {MODULES_DEP}, {where} "
                             f"ports.modules.{build} pins {sorted(ports)}")
        sets["ports"] = {"load": sorted(os.path.basename(r)[:-3] for r in ports), "files": sorted(closure)}
        staged |= closure
    if netapps is not None:
        closure = set()
        for rel in netapps:
            closure |= module_closure(rel, deps, item["archive"])
        if closure != set(netapps):
            raise BuildError(f"modules: the network services' modules need {sorted(closure)} by {MODULES_DEP}, {where} "
                             f"netapps.modules.{build} pins {sorted(netapps)}")
        sets["netapps"] = {"load": sorted(os.path.basename(r)[:-3] for r in netapps), "files": sorted(closure)}
        staged |= closure
    if bt_audio is not None:
        closure = set()
        for rel in bt_audio:
            closure |= module_closure(rel, deps, item["archive"])
        if closure != set(bt_audio):
            raise BuildError(f"modules: the Bluetooth audio test's modules need {sorted(closure)} by {MODULES_DEP}, "
                             f"{where} bt_audio.modules.{build} pins {sorted(bt_audio)}")
        sets["bt_audio"] = {"load": sorted(os.path.basename(r)[:-3] for r in bt_audio), "files": sorted(closure)}
        staged |= closure
    by_name = {os.path.basename(m)[:-3].replace("-", "_"): m for m in deps}
    for name, one in sorted(named.items()):
        tops = []
        for mod in one["load"]:
            if mod.replace("-", "_") not in by_name:
                raise BuildError(f"modules: games.modules.{build}.sets.{name}: {mod} is not in {item['archive']}'s "
                                 f"{MODULES_DEP}")
            tops.append(by_name[mod.replace("-", "_")])
        closure = set().union(*(module_closure(top, deps, item["archive"]) for top in tops))
        if closure != set(one["files"]):
            raise BuildError(f"modules: the {name} set ({' '.join(one['load'])}) needs {sorted(closure)} by "
                             f"{MODULES_DEP}, {where} games.modules.{build}.sets.{name} pins {sorted(one['files'])}")
        sets[name] = {"load": list(one["load"]), "files": sorted(closure)}
        staged |= closure
    dep_text = "".join(line + "\n" for line in dep_lines if ":" in line and line.split(":", 1)[0].strip() in staged)
    return {"build": build, "uname_r": uname, "vermagic": magic, "files": {r: files[r] for r in sorted(staged)},
            "dep_text": dep_text, "archive": item["archive"], "archive_sha256": found,
            "load": item["load"] if gpu else None, "report": {k: v for k, v in report.items()
                                                              if k[len(prefix) + 1:] in staged},
            "sets": sets}


def load_module_trees(kernel_dir: str, kernels: dict, games: dict, pins: dict, gpu: bool, wifi, bt=None,
                      ports=None, where: str = PINS, netapps=None, bt_audio=None) -> dict:
    """{uname_r: tree} for every kernel of the image (module_builds_for), each from its own build's
    archive (load_module_tree); wifi: None, or {"order": [...], "modules": {build: {path: sha256}}}.
    A kernel whose build has no Wi-Fi pins, when Wi-Fi is on, is refused. bt: the same form for Bluetooth; a kernel
    whose build has no Bluetooth pins gets none (a test image's fallback kernel): ppbt says unavailable under it.
    ports: None, or {build: {path: sha256}} (manifest ports.modules); a kernel whose build has no Ports pins, when
    Ports are on, is refused. netapps: None, or {build: {path: sha256}} (the pins' netapps.modules); a kernel whose
    build has none gets no TUN driver, and Tailscale says why it cannot start under it (ppts: no_tun). bt_audio: None,
    or {build: {path: sha256}} (the pins' bt_audio.modules, only for the Bluetooth audio test's image); a kernel whose
    build has none gets no loopback card."""
    chosen = module_builds_for(kernels, games, pins, where)
    trees = {}
    for build in sorted(set(chosen.values())):
        item = games["modules"][build]
        of_build = {n: k for n, k in kernels.items() if chosen[n] == build}
        wifi_set = None
        if wifi is not None:
            if build not in wifi["modules"]:
                raise BuildError(f"modules: {', '.join(sorted(of_build))} ({build}) has no Wi-Fi module set in {where} "
                                 "wireless.modules: Wi-Fi of another kernel would not load")
            wifi_set = {"order": wifi["order"], "files": wifi["modules"][build],
                        "closure_of_all": bool(wifi.get("closure_of_all"))}
        bt_set = None
        if bt is not None and build in bt["modules"]:
            bt_set = {"order": bt["order"], "files": bt["modules"][build]}
        if ports is not None and build not in ports:
            raise BuildError(f"modules: {', '.join(sorted(of_build))} ({build}) has no Ports module set in {where} "
                             "ports.modules: loop and squashfs of another kernel would not load")
        tree = load_module_tree(kernel_dir, build, item, of_build, gpu, wifi_set, bt_set,
                                ports[build] if ports is not None else None, where,
                                netapps.get(build) if netapps is not None else None,
                                bt_audio.get(build) if bt_audio is not None else None)
        tree["kernels"] = sorted(of_build)
        trees[tree["uname_r"]] = tree
    return trees


def stage_modules_list(stage: str) -> None:
    """/etc/paperplane-modules, which the builder writes from MODULES_BEFORE_FRAME (common.write_modules_list, as the V4's
    builder writes its own), after the device overlay. A device overlay's file must hold
    the same bytes (a frozen entries file's overlay has one, empty): a module listed there is refused, never dropped."""
    target = os.path.join(stage, *MODULES_LIST_FILE.split("/"))
    want = common.modules_list_text(MODULES_BEFORE_FRAME).encode()
    if os.path.lexists(target):
        same = False
        if os.path.isfile(target) and not os.path.islink(target):
            with open(target, "rb") as fh:
                same = fh.read() == want
        if not same:
            raise BuildError(f"/{MODULES_LIST_FILE} from the device overlay is not the builder's list "
                             "(none): no module may load before the menu's first frame")
    common.write_modules_list(stage, MODULES_BEFORE_FRAME)


def load_games_modules(kernel_dir: str, kernels: dict, games: dict, pins: dict, where: str = PINS) -> dict:
    """The GPU modules for the image's kernels (one tree per kernel build): load_module_trees with
    the GPU set only. Kept for callers that want the games modules alone."""
    return load_module_trees(kernel_dir, kernels, games, pins, gpu=True, wifi=None, where=where)


def stage_games(stage: str, libs, mesa, trees: dict) -> dict:
    """Writes the library set, Mesa's run-time files (both None when games are off) and the module
    trees onto the staged root. Refused: anything already at a path the builder owns (GAMES_OWNED_*
    with games on, lib/modules/ always), a path given twice, a module list (/etc/paperplane-modules)
    that is not empty. Returns the report."""
    owned_prefixes = GAMES_OWNED_PREFIXES if libs is not None else (MODULES_ROOT + "/",)
    owned_files = GAMES_OWNED_FILES if libs is not None else ()
    for base, _dirs, names in os.walk(stage):
        for name in names:
            rel = os.path.relpath(os.path.join(base, name), stage).replace(os.sep, "/")
            if rel.startswith(owned_prefixes) or rel in owned_files:
                raise BuildError(f"/{rel} is on the root before the {'games' if libs is not None else 'module'} files: "
                                 f"only the builder writes {', '.join('/' + p for p in owned_prefixes + owned_files)}")
    listed = os.path.join(stage, MODULES_LIST_FILE)
    if os.path.isfile(listed) and os.path.getsize(listed):
        raise BuildError(f"/{MODULES_LIST_FILE} is not empty: no module may load before the menu's first frame "
                         "(the menu loads panfrost after it, ppwifi the Wi-Fi modules when asked)")
    wanted = {}
    for source, part in (("libs", libs), ("mesa", mesa)):
        for rel, item in (part["files"].items() if part is not None else ()):
            if rel in wanted:
                raise BuildError(f"{rel} comes from both {wanted[rel][0]} and {source}")
            wanted[rel] = (source, item)
    for uname, tree in sorted(trees.items()):
        mod_prefix = f"{MODULES_ROOT}/{uname}/"
        for rel, data in tree["files"].items():
            wanted[mod_prefix + rel] = ("modules", {"data": data, "mode": 0o644})
        wanted[mod_prefix + MODULES_DEP] = ("modules", {"data": tree["dep_text"].encode(), "mode": 0o644})
    report = {"files": {}, "links": {}}
    for rel, (source, item) in sorted(wanted.items()):
        target = os.path.join(stage, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if "link" in item:
            os.symlink(item["link"], target)
            report["links"]["/" + rel] = {"target": item["link"], "from": source}
            continue
        with open(target, "wb") as fh:
            fh.write(item["data"])
        os.chmod(target, item["mode"])
        report["files"]["/" + rel] = {"sha256": sha256_bytes(item["data"]), "bytes": len(item["data"]),
                                      "mode": oct(item["mode"]), "from": source}
    return report


def elf_dynamic(blob: bytes, label: str) -> dict:
    """What the dynamic loader reads from an ELF64 little-endian file, as data: machine, type,
    interpreter, DT_NEEDED, DT_SONAME, RUNPATH/RPATH, the version needs {file: {index: (name, weak)}},
    the version definitions {index: name}, and the dynamic symbols (name, bind, defined, version
    index, hidden). Sizes come from DT_HASH or DT_GNU_HASH, as the loader finds them."""
    if len(blob) < 64 or blob[:4] != b"\x7fELF":
        raise BuildError(f"{label}: not an ELF file")
    if blob[4] != 2 or blob[5] != 1:
        return {"machine": None, "elf64": False}
    e_type, e_machine = struct.unpack_from("<HH", blob, 16)
    e_phoff = struct.unpack_from("<Q", blob, 32)[0]
    e_phentsize, e_phnum = struct.unpack_from("<HH", blob, 54)
    interp, dynamic, loads = None, None, []
    try:
        for i in range(e_phnum):
            at = e_phoff + i * e_phentsize
            p_type = struct.unpack_from("<I", blob, at)[0]
            p_offset, p_vaddr, _paddr, p_filesz = struct.unpack_from("<QQQQ", blob, at + 8)
            if p_type == 3:
                interp = blob[p_offset:p_offset + p_filesz].rstrip(b"\0").decode("utf-8", "replace")
            elif p_type == 2:
                dynamic = (p_offset, p_filesz)
            elif p_type == 1:
                loads.append((p_vaddr, p_offset, p_filesz))
        out = {"machine": e_machine, "elf64": True, "type": e_type, "interp": interp, "needed": [],
               "soname": None, "runpath": [], "verneed": {}, "verdef": {}, "symbols": []}
        if dynamic is None:
            return out

        def at(addr):
            for vaddr, offset, size in loads:
                if vaddr <= addr < vaddr + size:
                    return addr - vaddr + offset
            raise BuildError(f"{label}: address {addr:#x} is in no PT_LOAD")

        tags, needed, runs = {}, [], []
        pos, end = dynamic
        end += pos
        while pos + 16 <= end:
            tag, val = struct.unpack_from("<qQ", blob, pos)
            pos += 16
            if tag == 0:
                break
            if tag == DT_NEEDED:
                needed.append(val)
            elif tag in (DT_RPATH, DT_RUNPATH):
                runs.append(val)
            else:
                tags.setdefault(tag, val)
        if DT_STRTAB not in tags:
            return out
        strtab = at(tags[DT_STRTAB])

        def text(off):
            stop = blob.index(b"\0", strtab + off)
            return blob[strtab + off:stop].decode("utf-8", "replace")

        out["needed"] = [text(o) for o in needed]
        out["runpath"] = [text(o) for o in runs]
        out["soname"] = text(tags[DT_SONAME]) if DT_SONAME in tags else None
        if DT_VERNEED in tags:
            p = at(tags[DT_VERNEED])
            for _n in range(tags.get(DT_VERNEEDNUM, 0)):
                _ver, cnt, vn_file, vn_aux, vn_next = struct.unpack_from("<HHIII", blob, p)
                versions, a = {}, p + vn_aux
                for _c in range(cnt):
                    _hash, flags, other, name, nxt = struct.unpack_from("<IHHII", blob, a)
                    versions[other] = (text(name), bool(flags & VER_FLG_WEAK))
                    a += nxt
                out["verneed"].setdefault(text(vn_file), {}).update(versions)
                if not vn_next:
                    break
                p += vn_next
        if DT_VERDEF in tags:
            p = at(tags[DT_VERDEF])
            for _n in range(tags.get(DT_VERDEFNUM, 0)):
                _ver, _flags, ndx, cnt, _hash, vd_aux, vd_next = struct.unpack_from("<HHHHIII", blob, p)
                if cnt:
                    out["verdef"][ndx] = text(struct.unpack_from("<I", blob, p + vd_aux)[0])
                if not vd_next:
                    break
                p += vd_next
        if DT_SYMTAB in tags:
            symtab, entsize = at(tags[DT_SYMTAB]), tags.get(DT_SYMENT, 24)
            if DT_HASH in tags:
                count = struct.unpack_from("<I", blob, at(tags[DT_HASH]) + 4)[0]
            elif DT_GNU_HASH in tags:
                h = at(tags[DT_GNU_HASH])
                nbuckets, symoffset, bloom_size, _shift = struct.unpack_from("<IIII", blob, h)
                buckets_at = h + 16 + 8 * bloom_size
                buckets = struct.unpack_from(f"<{nbuckets}I", blob, buckets_at)
                count = max([symoffset] + list(buckets))
                if count > symoffset:
                    chain_at = buckets_at + 4 * nbuckets
                    while not struct.unpack_from("<I", blob, chain_at + 4 * (count - symoffset))[0] & 1:
                        count += 1
                    count += 1
            else:
                raise BuildError(f"{label}: a dynamic symbol table with no hash table: its size is unknown")
            versym = at(tags[DT_VERSYM]) if DT_VERSYM in tags else None
            for index in range(1, count):
                s = symtab + index * entsize
                name_off, info, _other, shndx = struct.unpack_from("<IBBH", blob, s)
                if not name_off:
                    continue
                ver = struct.unpack_from("<H", blob, versym + 2 * index)[0] if versym is not None else 1
                out["symbols"].append((text(name_off), info >> 4, shndx != 0, ver & 0x7FFF,
                                       bool(ver & VERSYM_HIDDEN)))
        return out
    except (struct.error, ValueError, IndexError) as exc:
        raise BuildError(f"{label}: unreadable ELF dynamic section: {exc}")


def check_games_root(stage: str, frontend, extra: tuple = (), ports: dict = None, only=None,
                     search_path: tuple = GAMES_SEARCH_PATH) -> dict:
    """Every ELF on the root is AArch64. Those in the library folder, under the frontend's folder, in extra
    (Bluetooth's BT_PROGRAMS) and, with Ports, those of ports.LOAD_RULES may be dynamic and must load as glibc would:
    the interpreter /lib/ld-linux-aarch64.so.1 on the root, every DT_NEEDED found on search_path (links followed
    inside the root), every needed version and non-weak undefined symbol defined in its load scope (breadth first),
    RUNPATH absent or empty. Every other ELF must be static. only: these root paths in place of the walk of the root
    (the RK3326's Ports check). search_path defaults to glibc's (GAMES_SEARCH_PATH); the RK3326's start.sh puts the
    frontend's ml/ first. Returns the report; refuses with every problem found."""
    front = frontend_folder(frontend) + "/" if frontend else None
    parsed, problems, warnings, consumers = {}, [], [], []

    def info_for(rel):
        if rel not in parsed:
            with open(os.path.join(stage, *rel.split("/")), "rb") as fh:
                parsed[rel] = elf_dynamic(fh.read(), "/" + rel)
        return parsed[rel]

    for rel in only or ():
        if info_for(rel).get("machine") != EM_AARCH64:
            problems.append(f"/{rel} is not AArch64")
        else:
            consumers.append(rel)
    for base, _dirs, names in os.walk(stage) if only is None else ():
        for name in sorted(names):
            full = os.path.join(base, name)
            rel = os.path.relpath(full, stage).replace(os.sep, "/")
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            with open(full, "rb") as fh:
                if fh.read(4) != b"\x7fELF":
                    continue
            info = info_for(rel)
            if info.get("machine") != EM_AARCH64:
                problems.append(f"/{rel} is not AArch64")
                continue
            dynamic = bool(info["interp"] or info["needed"])
            if rel.startswith(GAMES_LIB_DIR + "/") or (front and rel.startswith(front)) or rel in extra or \
                    (ports and (rel in ports["programs"] or rel.startswith(ports["dynload"]))):
                consumers.append(rel)
            elif dynamic:
                problems.append(f"/{rel} needs {info['interp'] or ''} {' '.join(info['needed'])}".rstrip() +
                                " outside the library folder and the frontend's folder")

    def own_path(owner):
        """An object's RUNPATH folders that this check follows (Debian's libpulse.so.0, for one, names
        /usr/lib/aarch64-linux-gnu/pulseaudio for its libpulsecommon): absolute, inside the library folder, on the
        root. glibc reads them for the object's own DT_NEEDED only, before the default path."""
        out = []
        for run in info_for(owner)["runpath"] or ():
            for e in run.split(":"):
                if e.startswith("/" + GAMES_LIB_DIR + "/") and ".." not in e.split("/") and \
                        os.path.isdir(os.path.join(stage, *e.strip("/").split("/"))):
                    out.append(e.strip("/"))
        return tuple(out)

    def lookup(soname, owner=None):
        for folder in (own_path(owner) if owner else ()) + tuple(search_path):
            final = resolve_on_stage(stage, f"/{folder}/{soname}")
            if final is not None and os.path.isfile(os.path.join(stage, *final.split("/"))):
                return final
        return None

    report = {}
    for rel in sorted(consumers):
        info = info_for(rel)
        entry = {"interp": info["interp"], "needed": info["needed"], "libraries": {}}
        if info["interp"] is not None:
            target = resolve_on_stage(stage, info["interp"]) if info["interp"].startswith("/") else None
            if info["interp"] != GAMES_INTERPRETER:
                problems.append(f"/{rel} names the interpreter {info['interp']}, not {GAMES_INTERPRETER}")
            elif target is None or info_for(target).get("machine") != EM_AARCH64:
                problems.append(f"/{rel}: its interpreter {info['interp']} is not on the root")
            else:
                entry["interp_resolves_to"] = "/" + target
        if info["runpath"]:
            entries = [e for run in info["runpath"] for e in run.split(":")]
            inside = set(own_path(rel))
            if any(e and e.strip("/") not in inside for e in entries):
                problems.append(f"/{rel} has RUNPATH/RPATH {info['runpath']}: libraries come from the default path "
                                f"only, or a folder of /{GAMES_LIB_DIR}/ on the root")
            elif any(entries):
                warnings.append(f"/{rel} has the RUNPATH {info['runpath']} (a folder of /{GAMES_LIB_DIR}/ on the root); "
                                "its own libraries are looked up there first, as glibc does")
            else:
                warnings.append(f"/{rel} has a RUNPATH of empty entries {info['runpath']!r} (glibc reads an empty "
                                "entry as the current folder); nothing is looked up there by this check")
        # The load scope, breadth first, as the dynamic loader builds it. A Python extension module is
        # loaded into python3.13, whose own symbols (the C API) come first in the global scope.
        scope, by_name, queue = [rel], {}, [rel]
        if ports and rel.startswith(ports["dynload"]):
            scope, queue = [ports["python"], rel], [ports["python"], rel]
        while queue:
            owner = queue.pop(0)
            for soname in info_for(owner)["needed"]:
                if soname in by_name:
                    continue
                final = lookup(soname, owner)
                if final is None:
                    problems.append(f"/{rel}: {soname} (needed by /{owner}) is not found in "
                                    f"{', '.join('/' + f for f in search_path)}")
                    by_name[soname] = None
                    continue
                if info_for(final).get("machine") != EM_AARCH64:
                    problems.append(f"/{rel}: {soname} at /{final} is not AArch64")
                    by_name[soname] = None
                    continue
                by_name[soname] = final
                entry["libraries"][soname] = "/" + final
                if final not in scope:
                    scope.append(final)
                    queue.append(final)
        # Versions needed by every object in the scope, against the library that gives them.
        for owner in scope:
            for soname, versions in info_for(owner)["verneed"].items():
                lib = by_name.get(soname)
                if lib is None:
                    if soname not in by_name:
                        problems.append(f"/{rel}: /{owner} needs versions of {soname}, which is not among its libraries")
                    continue
                have = set(info_for(lib)["verdef"].values())
                for _index, (version, weak) in sorted(versions.items()):
                    if version not in have and not weak:
                        problems.append(f"/{rel}: /{owner} needs {soname} version {version}, which /{lib} lacks")
        # Symbols: what this object takes, found in its scope with the version it names.
        defined = {}
        for obj in scope:
            oi = info_for(obj)
            for name, _bind, is_def, ver, hidden in oi["symbols"]:
                if is_def:
                    defined.setdefault(name, []).append((oi["verdef"].get(ver), hidden))
        need_names = {}
        for versions in info["verneed"].values():
            need_names.update(versions)
        unbound = []
        for name, bind, is_def, ver, _hidden in info["symbols"]:
            if is_def or bind == STB_WEAK:
                continue
            have = defined.get(name, [])
            version = need_names.get(ver, (None, False))[0] if ver > 1 else None
            if version is None:
                ok = any(not hidden for _v, hidden in have)
            else:
                ok = any(v == version for v, _h in have)
            if not ok:
                unbound.append(name + (f"@{version}" if version else ""))
        if unbound:
            problems.append(f"/{rel}: {len(unbound)} symbols not defined in its libraries: {', '.join(sorted(unbound)[:8])}"
                            + (" ..." if len(unbound) > 8 else ""))
        entry["scope"] = ["/" + s for s in scope]
        report["/" + rel] = entry
    if problems:
        raise BuildError("libraries: " + "; ".join(dict.fromkeys(problems)))
    used = sorted({lib for e in report.values() for lib in e["libraries"].values()})
    return {"consumers": report, "libraries_used": used, "warnings": warnings,
            "search_path": ["/" + f for f in search_path], "interpreter": GAMES_INTERPRETER}

# The root's room (PaperPlane's mke2fs, common.build_ext4: 4 KiB blocks; the family's layout and inodes, 16384 of 256
# bytes, 4 MiB of tables, for the Ports libraries' many files): checked before the root is packed, so that a root
# that does not fit is refused with its numbers instead of a failed mke2fs.
ROOT_FIRST_INODE = 11       # inodes 1-10 are reserved; 11 is lost+found


def root_room(stage: str, sectors: int, inode_count: int = common.ROOT_INODES,
              inode_size: int = common.ROOT_INODE_SIZE) -> dict:
    """An upper estimate of what the staged root needs on ext4 (data blocks per file, directory
    blocks, long link targets, one extent block per file over 4 extents' worth, the fixed metadata)
    against the partition's blocks and inodes."""
    block = common.EXT4_BLOCK_SIZE
    total_blocks = sectors * common.SECTOR // block
    groups = (total_blocks + 32767) // 32768
    metadata = 1 + groups * (1 + 2) + inode_count * inode_size // block + 4   # sb+gdt, bitmaps, tables, lost+found
    blocks, inodes, data_bytes = metadata + 1, 0, 0
    for base, dirs, names in os.walk(stage):
        entries = 0
        for name in dirs + names:
            full = os.path.join(base, name)
            inodes += 1
            entries += (8 + len(name.encode()) + 3) // 4 * 4
            if os.path.islink(full):
                if len(os.readlink(full).encode()) >= 60:
                    blocks += 1
            elif os.path.isfile(full):
                size = os.path.getsize(full)
                data_bytes += size
                count = (size + block - 1) // block
                blocks += count + (1 if count > 4 * 32768 else 0)
        blocks += max(1, (entries + 24 + block - 1) // block)
    free_inodes = inode_count - ROOT_FIRST_INODE
    return {"blocks_needed_estimate": blocks, "blocks_total": total_blocks, "inodes_needed": inodes,
            "inodes_free_for_files": free_inodes, "file_bytes": data_bytes, "block_size": block,
            "fits": blocks <= total_blocks and inodes <= free_inodes}


def check_root_room(stage: str, sectors: int, inodes: int = common.ROOT_INODES) -> dict:
    room = root_room(stage, sectors, inodes)
    if not room["fits"]:
        raise BuildError(f"the root does not fit its partition: about {room['blocks_needed_estimate']} of "
                         f"{room['blocks_total']} blocks of {room['block_size']} bytes and {room['inodes_needed']} of "
                         f"{room['inodes_free_for_files']} inodes ({room['file_bytes']} bytes in files); the "
                         "layout (the family's LAYOUT) is not changed by the builder")
    return room


def ext4_room(path: str) -> dict:
    """Free blocks and inodes of the packed root, from its superblock."""
    with open(path, "rb") as fh:
        fh.seek(1024)
        sb = fh.read(1024)
    inodes, blocks, _r, free_blocks, free_inodes = struct.unpack_from("<IIIII", sb, 0)
    return {"blocks": blocks, "free_blocks": free_blocks, "inodes": inodes, "free_inodes": free_inodes}


# The packed root's use (blocks or inodes, metadata included) above which the build warns: an update ships a whole
# file system of this size, so a root near its end leaves a later release no room to grow.
ROOT_FULL_WARN_PERCENT = 90


def root_full_warning(after: dict, limit: int = ROOT_FULL_WARN_PERCENT):
    """The warning for a packed root (ext4_room's numbers) more than limit percent full, by blocks or inodes, else
    None. A root that does not fit is refused before (check_root_room) or by mke2fs."""
    used = {what: (after[what] - after[f"free_{what}"], after[what]) for what in ("blocks", "inodes")}
    over = [f"{what} {n} of {total} ({n * 100 / total:.1f}%)" for what, (n, total) in used.items()
            if n * 100 > total * limit]
    if not over:
        return None
    return (f"the system's ext4 is more than {limit}% full: {', '.join(over)} in use; a later release has little room "
            "to grow within the slot's file system")

def resolve_on_stage(stage: str, path: str) -> str:
    """An absolute path on the root, links followed inside the staged root (an absolute target is
    taken from the root's top, as the device sees it). Returns the final path relative to the root,
    or None when it is not there, leaves the root, or loops."""
    rel = path.lstrip("/")
    for _hop in range(SYMLINK_HOPS):
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if ".." in parts:
            return None
        full = os.path.join(stage, *parts)
        if not os.path.lexists(full):
            return None
        if not os.path.islink(full):
            return "/".join(parts)
        target = os.readlink(full)
        rel = target.lstrip("/") if target.startswith("/") else "/".join(parts[:-1] + [target])
        rel = os.path.normpath(rel)
        if rel.startswith(".."):
            return None
    return None


def shebang(blob: bytes):
    """(interpreter, optional argument) of a #! line as Linux reads it (fs/binfmt_script.c: the
    interpreter up to the first blank, the rest of the line, trimmed, as one argument), or None."""
    if not blob.startswith(b"#!"):
        return None
    line = blob[2:].split(b"\n", 1)[0].decode("ascii", "replace").strip(" \t")
    if not line:
        return None
    parts = re.split(r"[ \t]+", line, maxsplit=1)
    return parts[0], (parts[1].strip(" \t") if len(parts) > 1 else None)


def code_lines(text: str):
    """(line number, line) of a script's lines that are not comments (the #! line is line 1)."""
    for number, line in enumerate(text.split("\n"), 1):
        if number > 1 and line.lstrip().startswith("#"):
            continue
        yield number, line


# ---------------------------------------------------------- busybox-boot ---
# The small start-up BusyBox (packages/busybox, the musl build in the build cache): its pin (a chip's busybox_boot, with
# the build's own pins file) and its bytes, read as data. Every chip's.

def load_busybox_boot_pin(pins: dict, manifest: str, repo_root: str) -> dict:
    """The small start-up BusyBox's pin: the manifest's busybox_boot (package and output: the build cache's file,
    variant, sha256, bytes, pins_file) and the build's own pins file (packages/busybox/pins.json, read only:
    outputs.<variant> and config.applets), which must agree. Returns {package, output, variant, sha256,
    bytes, applets, pins_file}."""
    item = pins.get("busybox_boot")
    keys = {"comment", "package", "output", "variant", "sha256", "bytes", "pins_file"}
    if not isinstance(item, dict) or set(item) != keys:
        raise common.BuildError(f"{manifest}: busybox_boot needs exactly {sorted(keys)}")
    if not (isinstance(item["package"], str) and isinstance(item["output"], str) and common.inside(item["pins_file"])
            and isinstance(item["variant"], str) and re.fullmatch(r"[0-9a-f]{64}", str(item["sha256"]))
            and isinstance(item["bytes"], int)):
        raise common.BuildError(f"{manifest}: busybox_boot: a package and its output, pins_file inside the repository, a "
                         "variant, a SHA-256 and a size")
    path = os.path.join(repo_root, item["pins_file"])
    try:
        with open(path) as fh:
            record = json.load(fh)
    except (OSError, ValueError) as exc:
        raise common.BuildError(f"busybox-boot: cannot read its pins file {item['pins_file']}: {exc}")
    record = common.read_locked_doc(repo_root, item["pins_file"], record)
    output = (record.get("outputs") or {}).get(item["variant"]) or {}
    if (output.get("sha256"), output.get("bytes")) != (item["sha256"], item["bytes"]):
        raise common.BuildError(f"busybox-boot: {manifest} pins {item['variant']} as {item['sha256'][:12]} "
                         f"({item['bytes']} bytes), {item['pins_file']} as {str(output.get('sha256'))[:12]} "
                         f"({output.get('bytes')} bytes): the two pins disagree")
    applets = (record.get("config") or {}).get("applets")
    if not (isinstance(applets, list) and applets and all(isinstance(a, str) and re.fullmatch(r"[a-z0-9_.\[-]+", a)
                                                          for a in applets)):
        raise common.BuildError(f"busybox-boot: {item['pins_file']} has no config.applets list")
    # pinned_by: the pins file that holds busybox_boot, the chip part (load_pins).
    return {"package": item["package"], "output": item["output"], "variant": item["variant"], "sha256": item["sha256"],
            "bytes": item["bytes"], "applets": sorted(applets), "pins_file": item["pins_file"],
            "pinned_by": pins.get(common.CHIP_KEY, manifest)}


def busybox_boot_file(pin: dict, repo_root: str) -> str:
    """The pinned busybox-boot's file: the package's output in the build cache, built first when missing
    (tools/pkg.py)."""
    return common.pinned_file(repo_root, pin)


def applet_table(names: list) -> bytes:
    """BusyBox's applet name table as the binary holds it (applet_names in include/applet_tables.h,
    made by applets/applet_tables.c): the names in order, each with its NUL, and one more NUL."""
    return b"".join(n.encode() + b"\0" for n in sorted(names)) + b"\0"


def read_busybox_boot(path: str, pin: dict, manifest: str) -> dict:
    """The busybox-boot file, read as data (never run): missing, another hash or size, not an ELF,
    or without the pinned applet list as its applet table, refused. Returns its blob and report."""
    if not os.path.isfile(path):
        raise common.BuildError(f"busybox-boot: {path} is missing (tools/pkg.py build {pin.get('package', 'busybox')})")
    with open(path, "rb") as fh:
        blob = fh.read()
    found = sha256_bytes(blob)
    if found != pin["sha256"] or len(blob) != pin["bytes"]:
        raise common.BuildError(f"busybox-boot: {path} is {found[:12]} ({len(blob)} bytes), not the pinned "
                         f"{pin['variant']} build {pin['sha256'][:12]} ({pin['bytes']} bytes, {manifest})")
    if blob[:4] != b"\x7fELF":
        raise common.BuildError(f"busybox-boot: {path} is not an ELF file")
    if blob.count(applet_table(pin["applets"])) != 1:
        raise common.BuildError(f"busybox-boot: {path} has no applet table equal to the pinned list "
                         f"{' '.join(pin['applets'])} ({pin['pins_file']} config.applets)")
    return {"blob": blob, "report": {"path": "/" + BUSYBOX_BOOT_PATH, "mode": "0755", "links": [],
                                     "sha256": found, "bytes": len(blob), "variant": pin["variant"],
                                     "applets": pin["applets"],
                                     "pinned_in": [pin.get("pinned_by", manifest), pin["pins_file"]]}}


def check_startup_scripts(stage: str, frontend: dict, applets: dict) -> dict:
    """The start-up path, checked statically on the staged root: each script exists, is executable
    and starts with a #! line whose interpreter is an ELF program on the root (links followed); a
    BusyBox interpreter (applets: {root path: [applets]}) has the applet the line runs (the
    argument when the name it is called by starts with "busybox", else that name); every
    "/bin/busybox-boot <applet>" in any script on the root, and "/bin/busybox <applet>" in the
    start-up scripts, names an applet that binary has. Refused otherwise. Returns the report."""
    scripts = list(STARTUP_SCRIPTS)
    if frontend:
        scripts.append(f"{frontend_folder(frontend)}/{FRONTEND_START}")
    report, problems = {}, []
    for rel in scripts:
        full = os.path.join(stage, *rel.split("/"))
        if os.path.islink(full) or not os.path.isfile(full):
            problems.append(f"/{rel} is not a file on the root")
            continue
        if not os.stat(full).st_mode & 0o111:
            problems.append(f"/{rel} is not executable")
        with open(full, "rb") as fh:
            blob = fh.read()
        line = shebang(blob)
        if line is None:
            problems.append(f"/{rel} has no #! line")
            continue
        interp, arg = line
        target = resolve_on_stage(stage, interp) if interp.startswith("/") else None
        entry = {"interpreter": interp, "argument": arg, "resolves_to": target and "/" + target}
        report["/" + rel] = entry
        if target is None:
            problems.append(f"/{rel} names the interpreter {interp}, which is not on the root")
            continue
        tfull = os.path.join(stage, *target.split("/"))
        head = b""
        if os.path.isfile(tfull):
            with open(tfull, "rb") as fh:
                head = fh.read(4)
        if head != b"\x7fELF" or not os.stat(tfull).st_mode & 0o111:
            problems.append(f"/{rel}: its interpreter {interp} (/{target}) is not an executable program")
            continue
        if target in applets:
            called = os.path.basename(interp)
            applet = arg if called.startswith("busybox") else called
            entry["applet"] = applet
            if called.startswith("busybox") and arg is None:
                problems.append(f"/{rel}: #!{interp} names no applet")
            elif applet not in applets[target]:
                problems.append(f"/{rel}: #!{interp}{' ' + arg if arg else ''} runs the applet {applet}, "
                                f"which /{target} lacks")
        elif called_is_busybox(interp):
            problems.append(f"/{rel}: {interp} is not a BusyBox this builder knows")
    # "/bin/busybox-boot <applet>" anywhere on the root; "/bin/busybox <applet>" in the start-up scripts.
    for base, _dirs, names in os.walk(stage):
        for name in sorted(names):
            full = os.path.join(base, name)
            rel = os.path.relpath(full, stage).replace(os.sep, "/")
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            with open(full, "rb") as fh:
                blob = fh.read()
            if blob[:4] == b"\x7fELF" or b"\0" in blob[:4096]:
                continue
            checks = [(BB_BOOT_CALL, BUSYBOX_BOOT_PATH)]
            if rel in scripts:
                checks.append((BB_FULL_CALL, BUSYBOX_FULL_PATH))
            text = blob.decode("utf-8", "replace")
            for number, line in code_lines(text):
                for pattern, binary in checks:
                    for m in pattern.finditer(line):
                        used = report.setdefault("/" + rel, {}).setdefault("applets_named", [])
                        if ["/" + binary, m.group(1)] not in used:
                            used.append(["/" + binary, m.group(1)])
                        if binary not in applets:
                            problems.append(f"/{rel}:{number} runs /{binary}, which is not on the root")
                        elif m.group(1) not in applets[binary]:
                            problems.append(f"/{rel}:{number} runs /{binary} {m.group(1)}, an applet it lacks")
    if problems:
        raise BuildError("start-up path: " + "; ".join(dict.fromkeys(problems)) +
                         " (a broken start-up path is a black screen with no record)")
    return report


def called_is_busybox(interp: str) -> bool:
    return os.path.basename(interp).startswith("busybox")


def frontend_folder(frontend: dict) -> str:
    """The frontend's folder on the root, as boot.sh finds it: $FRONTEND_ROOT/<frontend word>, with
    FRONTEND_ROOT /frontend (system/lib/paperplane/common.sh) and the word the frontend's name."""
    return f"frontend/{frontend['name']}"
