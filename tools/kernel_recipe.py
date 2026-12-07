#!/usr/bin/env python3
"""The kernel recipe reader for tools/build_kernel.sh (stdlib only; run with python3 -I).

  kernel_recipe.py plan CHIP KERNEL PLAN        check the recipe and write the build plan (one item per line)
  kernel_recipe.py record CHIP KERNEL OUT_ROOT REPRO IMAGE_TAG IMAGE_ID
                                                after the build: pins.json, every output checked against its pin
  kernel_recipe.py dtb-report CHIP DTB          the chip's device tree report for one built tree

The recipe: packages/linux/package.json (the source and the shared patches) and chips/<chip>/kernel/kernels.json (the
chip's values, patches and kernels). Patches apply shared first, then the chip's, each in number order, and every file
of each patch folder must be listed. The config must hold every line of chips/<chip>/kernel/keep.list and
CONFIG_LOCALVERSION="-pp1-<kernel>".

Plan lines: "set <key> <value>", "config <path>", "patch <shared|chip> <fuzz> <file>", "fuzzed <file>: <hunk line>",
"device <name>" (its dts/<prefix>*.dts are copied), "tree <device|chip> <tree>", "firmware <device|chip>" (the
panel tables of devices/<device>/firmware/ or chips/<chip>/kernel/firmware/: tables of models with no device folder
yet), "string <minimum> <text>".
"""
import hashlib
import json
import os
import re
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import locks  # noqa: E402  (tools/locks.py: the expected output hashes, locks/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = "packages/linux/package.json"
SHARED = "packages/linux/patches"
NAME = re.compile(r"[0-9]{4}-[A-Za-z0-9._-]+\.patch")
CHIP_KEYS = {"family", "dts_arch", "dts_prefix", "out_dir", "build_timestamp", "source_date_epoch", "image_strings",
             "dtb_report"}


class RecipeError(Exception):
    pass


def load(rel, root):
    """A JSON file of the repository at root; a pins file with its lock merged in (tools/locks.py)."""
    with open(os.path.join(root, rel)) as fh:
        doc = json.load(fh)
    try:
        return locks.merged(doc, root, rel)
    except locks.LockError as exc:
        raise RecipeError(str(exc))


def firmware_dir(root, chip, owner):
    """The panel tables of a plan's "firmware <device|chip>" line."""
    if owner == "chip":
        return os.path.join(root, "chips", chip, "kernel", "firmware", "panels")
    return os.path.join(root, "devices", owner, "firmware", "panels")


def recipe_path(chip):
    return f"chips/{chip}/kernel/kernels.json"


def series(rel_dir, entries, where, first, last, root):
    """Checks one flat series: entries in number order, numbers in [first, last], exactly the folder's files."""
    if not isinstance(entries, list) or not entries:
        raise RecipeError(f"{where}: no patch list")
    names, out = [], []
    for e in entries:
        if not isinstance(e, dict) or set(e) - {"file", "fuzz", "fuzzed_hunks", "origin"}:
            raise RecipeError(f"{where}: patch entry {e!r}: keys file, fuzz, origin (and fuzzed_hunks)")
        name = e.get("file")
        if not isinstance(name, str) or not NAME.fullmatch(name) or not first <= int(name[:4]) <= last:
            raise RecipeError(f"{where}: patch {name!r} is not NNNN-<what>.patch numbered {first:04d}-{last:04d}")
        if e.get("fuzz") not in (0, 2):
            raise RecipeError(f"{where}: {name}: fuzz must be 0 or 2")
        hunks = e.get("fuzzed_hunks", [])
        if not isinstance(hunks, list) or (hunks and e["fuzz"] == 0) or \
                not all(isinstance(h, str) and " with fuzz " in h for h in hunks):
            raise RecipeError(f"{where}: {name}: fuzzed_hunks only for fuzz 2, each a 'with fuzz' line of patch")
        origin = e.get("origin")
        if not isinstance(origin, dict) or not isinstance(origin.get("by"), str) or \
                (origin["by"] != "ours" and not all(isinstance(origin.get(k), str) for k in ("project", "commit", "path"))):
            raise RecipeError(f"{where}: {name}: origin must say by (ours, or the project with its commit and path)")
        names.append(name)
        out.append(e)
    if names != sorted(names) or len(set(names)) != len(names):
        raise RecipeError(f"{where}: the patches are not in number order, or one is listed twice")
    have = sorted(n for n in os.listdir(os.path.join(root, rel_dir)))
    if have != names:
        raise RecipeError(f"{where}: {rel_dir} holds {', '.join(sorted(set(have) ^ set(names)))} "
                          "that the list does not (or the other way round)")
    for name in names:
        with open(os.path.join(root, rel_dir, name), "rb") as fh:
            if not fh.readline().startswith(b"Origin: "):
                raise RecipeError(f"{rel_dir}/{name}: its first line is not Origin:")
    return out


def config_values(path):
    out = {}
    with open(path) as fh:
        for line in fh:
            m = re.match(r"^(CONFIG_\w+)=(.*)$", line) or re.match(r"^# (CONFIG_\w+) is not set$", line)
            if m:
                out[m.group(1)] = m.group(2) if m.lastindex == 2 else "n"
    return out


def keep_missing(config, keep_list):
    """The lines of the keep list a config lacks."""
    have, missing = config_values(config), []
    with open(keep_list) as fh:
        for line in fh:
            line = line.rstrip("\n")
            m = re.match(r"^# (CONFIG_\w+) is not set$", line)
            if m:
                if have.get(m.group(1), "n") != "n":
                    missing.append(line)
            elif line.startswith("CONFIG_"):
                sym, _, val = line.partition("=")
                if have.get(sym) != val:
                    missing.append(line)
    return missing


def family_devices(root, family):
    """The devices whose chip (device.json chip) is built by family (chips/<chip>/chip.json family)."""
    devs = os.path.join(root, "devices")
    found = []
    for n in sorted(os.listdir(devs)):
        if not os.path.isfile(os.path.join(devs, n, "device.json")):
            continue
        chip = load(os.path.join("devices", n, "device.json"), root).get("chip")
        if isinstance(chip, str) and load(os.path.join("chips", chip, "chip.json"), root).get("family") == family:
            found.append(n)
    return found


def plan(chip, kernel, root=ROOT):
    """The build plan as a list of lines; RecipeError on anything wrong."""
    where = recipe_path(chip)
    if not re.fullmatch(r"[a-z0-9]+", chip) or not os.path.isfile(os.path.join(root, where)):
        raise RecipeError(f"no chip {chip!r}: no {where}")
    pkg, data = load(PACKAGE, root), load(where, root)
    if data.get("format") != 2 or not isinstance(data.get("kernels"), dict) or not isinstance(data.get("chip"), dict):
        raise RecipeError(f"{where}: not format 2 with chip and kernels objects")
    c = data["chip"]
    if set(c) != CHIP_KEYS:
        raise RecipeError(f"{where}: chip must have exactly {', '.join(sorted(CHIP_KEYS))}")
    if kernel not in data["kernels"]:
        raise RecipeError(f"{where}: no kernel {kernel!r}: the kernels are {', '.join(data['kernels'])}")
    k = data["kernels"][kernel]
    unknown = sorted(set(k) - {"config", "devices", "trees"})
    if unknown:
        raise RecipeError(f"{where}: {kernel}: unknown keys {', '.join(unknown)}")
    src = pkg.get("source") or {}
    if not (isinstance(src.get("url"), str) and re.fullmatch(r"[0-9a-f]{64}", str(src.get("sha256")))
            and src.get("file") == f"linux-{pkg.get('version')}.tar.xz"):
        raise RecipeError(f"{PACKAGE}: source must have url, sha256 and file linux-<version>.tar.xz")
    lines = [f"set version {pkg['version']}", f"set url {src['url']}", f"set sha256 {src['sha256']}"]
    for key in ("dts_arch", "dts_prefix", "out_dir", "source_date_epoch", "family"):
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", str(c[key])):
            raise RecipeError(f"{where}: chip.{key} {c[key]!r}")
        lines.append(f"set {key} {c[key]}")
    if not re.fullmatch(r"[A-Za-z0-9: ]+", c["build_timestamp"]):
        raise RecipeError(f"{where}: chip.build_timestamp {c['build_timestamp']!r}")
    lines.append(f"set build_timestamp {c['build_timestamp']}")
    cfg = k.get("config")
    if cfg != f"chips/{chip}/kernel/linux.config" or not os.path.isfile(os.path.join(root, cfg)):
        raise RecipeError(f"{where}: {kernel}: config must be chips/{chip}/kernel/linux.config, a file")
    keep = os.path.join(root, f"chips/{chip}/kernel/keep.list")
    missing = keep_missing(os.path.join(root, cfg), keep)
    if missing:
        raise RecipeError(f"{cfg}: the keep list's {', '.join(missing)} missing")
    if config_values(os.path.join(root, cfg)).get("CONFIG_LOCALVERSION") != f'"-pp1-{kernel}"':
        raise RecipeError(f"{cfg}: CONFIG_LOCALVERSION is not \"-pp1-{kernel}\"")
    lines.append(f"config {cfg}")
    first = {"rk3326": 1001, "h700": 2001}.get(chip)
    if first is None:
        raise RecipeError(f"{chip}: no patch number range (rk3326 1001-1999, h700 2001-2999)")
    for label, rel_dir, entries, lo, hi in (("shared", SHARED, pkg.get("patches"), 1, 999),
                                            ("chip", f"chips/{chip}/kernel/patches", data.get("patches"), first,
                                             first + 998)):
        for e in series(rel_dir, entries, PACKAGE if label == "shared" else where, lo, hi, root):
            lines.append(f"patch {label} {e['fuzz']} {e['file']}")
            lines += [f"fuzzed {e['file']}: {h}" for h in e.get("fuzzed_hunks", [])]
    devs = family_devices(root, c["family"])
    prefix = c["dts_prefix"]
    if ("devices" in k) == ("trees" in k):
        raise RecipeError(f"{where}: {kernel}: devices (trees from devices/<device>/dts) or trees (the chip's), one")
    if "devices" in k:
        want = devs if k["devices"] == "all" else k["devices"]
        if not isinstance(want, list) or not want or [d for d in want if d not in devs]:
            raise RecipeError(f"{where}: {kernel}: devices must be 'all' or devices of family {c['family']} "
                              f"({', '.join(devs)})")
        for d in want:
            trees = sorted(n[len(prefix):-4] for n in os.listdir(os.path.join(root, "devices", d, "dts"))
                           if n.startswith(prefix) and n.endswith(".dts"))
            if not trees:
                raise RecipeError(f"{where}: {kernel}: devices/{d}/dts/ has no {prefix}*.dts")
            lines.append(f"device {d}")
            lines += [f"tree {d} {t}" for t in trees]
    else:
        trees = k["trees"]
        if not isinstance(trees, list) or not trees or len(set(trees)) != len(trees):
            raise RecipeError(f"{where}: {kernel}: trees must be a list of names")
        for t in trees:
            if not re.fullmatch(r"[a-z0-9-]+", str(t)) or \
                    not os.path.isfile(os.path.join(root, f"chips/{chip}/kernel/dts/{prefix}{t}.dts")):
                raise RecipeError(f"{where}: {kernel}: tree {t!r}: no chips/{chip}/kernel/dts/{prefix}{t}.dts")
            lines.append(f"tree chip {t}")
    if os.path.isdir(os.path.join(root, f"chips/{chip}/kernel/firmware")):
        lines.append("firmware chip")
    # Every device's firmware/ goes into one folder: a file name two devices carry must be the same bytes in both.
    seen = {}
    for d in devs:
        if os.path.isdir(os.path.join(root, "devices", d, "firmware")):
            lines.append(f"firmware {d}")
            for dp, _dn, fs in sorted(os.walk(os.path.join(root, "devices", d, "firmware"))):
                for f in fs:
                    rel = os.path.relpath(os.path.join(dp, f), os.path.join(root, "devices", d, "firmware"))
                    with open(os.path.join(dp, f), "rb") as fh:
                        digest = hashlib.sha256(fh.read()).hexdigest()
                    if seen.setdefault(rel, (d, digest))[1] != digest:
                        raise RecipeError(f"devices/{d}/firmware/{rel} differs from devices/{seen[rel][0]}/firmware/{rel}: "
                                          "a table several devices carry is the same bytes in each folder")
    strings = c["image_strings"]
    if not isinstance(strings, dict) or not all(isinstance(v, int) and v >= 0 and "\n" not in s
                                                for s, v in strings.items()):
        raise RecipeError(f"{where}: chip.image_strings: text -> the minimum count")
    lines += [f"string {n} {s}" for s, n in strings.items()]
    if not isinstance(c["dtb_report"], list):
        raise RecipeError(f"{where}: chip.dtb_report must be a list")
    return lines


# ------------------------------------------------------------------------------------------- the DTB report ---

def fdt(blob):
    """{path: {prop: bytes}} and {path: [child names]} of a device tree blob (the kernel build's own output)."""
    magic, _total, off_struct, off_strings = struct.unpack(">IIII", blob[:16])
    if magic != 0xD00DFEED:
        raise RecipeError("not a device tree blob")
    props, children, stack, pos = {}, {}, [], off_struct
    while True:
        token = struct.unpack(">I", blob[pos:pos + 4])[0]
        pos += 4
        if token == 1:
            end = blob.index(b"\0", pos)
            name = blob[pos:end].decode("ascii")
            pos = (end + 4) & ~3
            path = (stack[-1].rstrip("/") + "/" + name) if stack else "/"
            if stack:
                children[stack[-1]].append(name)
            stack.append(path)
            props[path], children[path] = {}, []
        elif token == 2:
            stack.pop()
        elif token == 3:
            length, nameoff = struct.unpack(">II", blob[pos:pos + 8])
            pos += 8
            end = blob.index(b"\0", off_strings + nameoff)
            props[stack[-1]][blob[off_strings + nameoff:end].decode("ascii")] = blob[pos:pos + length]
            pos = (pos + length + 3) & ~3
        elif token == 4:
            continue
        elif token == 9:
            return props, children
        else:
            raise RecipeError(f"bad device tree token {token}")


def value(raw, kind):
    if kind == "string":
        return raw.rstrip(b"\0").decode("ascii", "replace").replace("\0", " ")
    cells = struct.unpack(f">{len(raw) // 4}I", raw[:len(raw) // 4 * 4])
    return " ".join(str(c) if kind == "u32" else f"0x{c:x}" for c in cells)


def dtb_report(spec, blob):
    """One line per item of the chip's dtb_report (a missing node or property reads as its default, or "none")."""
    props, children = fdt(blob)
    out = []
    for item in spec:
        label = item["label"]
        if "each" in item:
            parent = item["each"]
            out.append(f"{label}: {' '.join(children.get(parent, [])) or 'none'}")
            for child in children.get(parent, []):
                p = props[parent.rstrip("/") + "/" + child]
                words = [f"{key}={value(p[name], kind) if name in p else '-'}" for key, name, kind in item.get("get", [])]
                if "props" in item:
                    words += [n for n in p if re.search(item["props"], n)]
                out.append(f"  {child}: {' '.join(words)}")
            continue
        node = props.get(item["node"])
        if node is None:
            out.append(f"{label}: {item.get('default', 'none')} (no node)")
        elif item.get("children"):
            out.append(f"{label}: {' '.join(children[item['node']])}")
        elif item.get("count_children"):
            out.append(f"{label}: {len(children[item['node']])}")
        elif "props" in item:
            names = [n for n in node if re.search(item["props"], n)] if item["props"] else list(node)
            out.append(f"{label}: {len(names) if item.get('count_props') else ' '.join(names)}")
        elif item["prop"] not in node:
            out.append(f"{label}: {item.get('default', 'none')}")
        else:
            text = value(node[item["prop"]], item["as"])
            if "count" in item:
                text = str(text.count(item["count"]))
            elif "findall" in item:
                text = ";".join(re.findall(item["findall"], text))
            out.append(f"{label}: {text}")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------------- the record ---

def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pins_for(chip, kernel, root=ROOT):
    """{output name: (sha256, where)}: the image builder's pins of this kernel's outputs, from every device of the
    chip's family (its device part and the chip-wide part it names)."""
    family = load(recipe_path(chip), root)["chip"]["family"]
    pins = {}
    for d in family_devices(root, family):
        facts = load(f"devices/{d}/device.json", root)
        part = load(facts["pins"], root)
        for rel, mf in ((facts["pins"], part), (part["chip"], load(part["chip"], root))):
            got = {k[len(kernel) + 1:]: v for k, v in (mf.get("kernel", {}).get("pins") or {}).items()
                   if k.startswith(kernel + "/")}
            mod = (mf.get("games", {}).get("modules") or {}).get(kernel)
            if isinstance(mod, dict) and mod.get("archive") == f"{kernel}/modules.tgz":
                got["modules.tgz"] = mod["archive_sha256"]
            for name, v in got.items():
                if name in pins and pins[name][0] != v:
                    raise RecipeError(f"{kernel}/{name}: {pins[name][1]} and {rel} pin different hashes")
                pins.setdefault(name, (v, rel))
    return pins


def record(chip, kernel, out_root, repro, image_tag, image_id, root=ROOT):
    d = os.path.join(out_root, kernel)
    lines = [line.split(" ", 3) for line in open(os.path.join(d, "plan.txt")).read().splitlines()]
    sets = {x[1]: " ".join(x[2:]) for x in lines if x[0] == "set"}
    found, strings = {}, {}
    for line in open(os.path.join(d, "info.txt")):
        key, _, rest = line.rstrip("\n").partition(" ")
        if key == "string_count":
            count, _, text = rest.partition(" ")
            strings[text] = int(count)
        else:
            found[key] = rest

    def entry(path, base=root):
        return {"path": os.path.relpath(path, base), "sha256": sha(path), "size": os.path.getsize(path)}

    pins = pins_for(chip, kernel, root)
    trees = [(x[1], x[2]) for x in lines if x[0] == "tree"]
    outputs = ["Image", "Image.gz", "Image.lz4", "modules.tgz"] + [f"{t}.dtb" for _, t in trees]
    checked, unpinned, bad = {}, [], []
    for name in outputs:
        got = sha(os.path.join(d, name))
        if name in pins:
            want, where = pins[name]
            checked[name] = {"sha256": got, "pin": where, "matches": got == want}
            if got != want:
                bad.append(f"{name} is {got[:12]}, pinned {want[:12]} in {where}")
        else:
            unpinned.append(name)
    for x in lines:
        if x[0] != "string":
            continue
        want, text = int(x[1]), " ".join(x[2:])
        if strings.get(text, 0) < want:
            bad.append(f"the Image holds {strings.get(text, 0)} of '{text}', wanted {want}")
    vermagic = f"{found.get('uname_r')} SMP preempt pp1 mod_unload modversions aarch64"
    if strings.get(vermagic, 0) < 1:
        bad.append(f"no '{vermagic}' in the Image")
    cfg = [x[1] for x in lines if x[0] == "config"][0]
    if config_values(os.path.join(root, cfg)).get("CONFIG_LOGO_LINUX_CLUT224") == "y" and found.get("logo_symbols") != "1":
        bad.append("the logo is not in System.map once")
    kdir = os.path.join(root, f"chips/{chip}/kernel")
    devs_dts = [entry(os.path.join(root, "devices", x[1], "dts", f"{sets['dts_prefix']}{x[2]}.dts"))
                for x in lines if x[0] == "tree" and x[1] != "chip"]
    rec = {
        "note": f"Written by tools/build_kernel.sh {chip} {kernel} (recipes {PACKAGE} and {recipe_path(chip)}).",
        "chip": chip, "kernel": kernel,
        "source": {"url": sets["url"], "sha256": sets["sha256"], "file": f"linux-{sets['version']}.tar.xz"},
        "patches": [dict(entry(os.path.join(root, SHARED if x[1] == "shared" else f"chips/{chip}/kernel/patches", x[3])),
                         series=x[1], fuzz=int(x[2])) for x in lines if x[0] == "patch"],
        "config": entry(os.path.join(root, cfg)),
        "keep_list": entry(os.path.join(kdir, "keep.list")),
        "recipes": [entry(os.path.join(root, PACKAGE)), entry(os.path.join(root, recipe_path(chip)))],
        "device_inputs": [entry(os.path.join(kdir, "dts", n)) for n in sorted(os.listdir(os.path.join(kdir, "dts")))]
                         + devs_dts
                         + [entry(os.path.join(dp, f)) for x in lines if x[0] == "firmware"
                            for dp, _dn, fs in sorted(os.walk(firmware_dir(root, chip, x[1])))
                            for f in sorted(fs)],
        "container": {"image_tag": image_tag, "image_id": image_id, "platform": "linux/arm64", "network": "none"},
        "build_env": {"KBUILD_BUILD_USER": "paperplane", "KBUILD_BUILD_HOST": "docker",
                      "KBUILD_BUILD_TIMESTAMP": sets["build_timestamp"], "KBUILD_BUILD_VERSION": "1",
                      "SOURCE_DATE_EPOCH": int(sets["source_date_epoch"]),
                      "build_path": f"/build/linux-{sets['version']}"},
        "toolchain": {k: found.get(v) for k, v in (("gcc", "gcc"), ("ld", "ld"), ("make", "make"), ("dtc", "dtc"),
                                                   ("gzip", "gzip_version"), ("lz4", "lz4_version"))},
        "uname_r": found.get("uname_r"),
        "banner": found.get("banner"),
        "initcalls_in_system_map": int(found.get("initcalls", "0")),
        "module_count": int(found.get("modules", "0")),
        "builtin": found.get("builtin"),
        "strings": strings,
        "lz4_header": found.get("lz4_header"),
        "sizes": {k: int(found[k]) for k in ("image_size", "image_lz4_9_size", "image_gzip9_size") if k in found},
        "outputs": {n: entry(os.path.join(d, n), out_root) for n in outputs + ["System.map", ".config", "modules.list"]},
        "trees": {f"{t}.dtb": dev for dev, t in trees},
        "checked_against_pins": checked,
        "unpinned": unpinned,
    }
    if repro == "1":
        r = os.path.join(out_root, "repro", kernel)
        same = {n: os.path.exists(os.path.join(r, n)) and sha(os.path.join(d, n)) == sha(os.path.join(r, n))
                for n in outputs + ["System.map", ".config", "modules.list"]}
        rec["second_build_identical"] = same
        bad += [f"{n} differs in the second build" for n, ok in same.items() if not ok]
    with open(os.path.join(d, "pins.json"), "w") as fh:
        json.dump(rec, fh, indent=2)
        fh.write("\n")
    for n, c in checked.items():
        print(f"{kernel}/{n} {c['sha256'][:16]} {'= pin' if c['matches'] else 'NOT the pin'} ({c['pin']})")
    for n in unpinned:
        print(f"{kernel}/{n} {sha(os.path.join(d, n))[:16]} no pin")
    if bad:
        raise RecipeError(f"{kernel}: " + "; ".join(bad))


def main(argv):
    try:
        if len(argv) == 4 and argv[0] == "plan":
            lines = plan(argv[1], argv[2])
            with open(argv[3], "w") as fh:
                fh.write("\n".join(lines) + "\n")
        elif len(argv) == 7 and argv[0] == "record":
            record(*argv[1:])
        elif len(argv) == 3 and argv[0] == "dtb-report":
            spec = load(recipe_path(argv[1]), ROOT)["chip"]["dtb_report"]
            with open(argv[2], "rb") as fh:
                sys.stdout.write(dtb_report(spec, fh.read()))
        else:
            sys.exit(__doc__)
    except RecipeError as e:
        sys.exit(f"{e}")


if __name__ == "__main__":
    main(sys.argv[1:])
