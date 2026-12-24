#!/bin/bash
# Fetch the shared libraries the H700 games stack (Mesa, RetroArch, the libretro cores) needs on the device, as pinned
# Debian trixie packages from snapshot.debian.org, and unpack the files the device needs into work/h700-libs/. The
# image builder stages the tree later.
#
#   tools/fetch_debian_set.sh          # verify, fetch, unpack twice, compare, rewrite the manifest
#   tools/fetch_debian_set.sh pin      # set each package's URL, SHA-256 and size from the signed index
#   tools/fetch_debian_set.sh check    # resolve Mesa's, RetroArch's and the cores' libraries against the tree
#   tools/fetch_debian_set.sh smoke    # run RetroArch and each core in a root holding only these files
#
# The package list, and what is taken from each package and why, are in packages/debian-sets/games-libs.json.
# The pins must equal Debian's signed index for the snapshot (InRelease checked with sqv; at least one signer a pinned
# fingerprint), and each .deb its pin before it is read. Downloads are untrusted: the host only hashes and copies them,
# and they are unpacked only in throwaway containers (--rm, --network none, names pp-h700-libs-*) by Python's tarfile,
# file by file; no maintainer script is run. Nothing else is touched.
#
# Output (work/h700-libs/, not in git): root/, copyright/, rebuild/ (the second unpack), run/ and check/. check and
# smoke run the tree's own loader in a chroot holding only the tree, glvnd, Mesa, the H700 RetroArch and the cores;
# smoke runs each core on a generated test program (the menu's tests/make_test_roms.py) with null video, audio and
# input.
#
# Environment: OUT_ROOT, MESA_INSTALL, GLVND_TREE, CORES_DIR, H700_RETROARCH, MENU_REPO (check, smoke; default
# PAPERPLANE_MENU, else ../paperplane-menu), V4_RETROARCH (check only, optional), H700_RA_CFG (smoke only).
# LIBS_MANIFEST (pin and all only): another set of the same form, with its OUT_ROOT:
# packages/debian-sets/games-glvnd.json (work/h700-glvnd), ports-libs.json (work/h700-ports-libs), gl-build-debs.json
# (work/gl-build-debs) or packages/mesa/build-debs.json (work/mesa-build-debs); unset, the games set.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WHAT="${1:-all}"
case "$WHAT" in
  all | pin | check | smoke) ;;
  *) echo "usage: $0 [all|pin|check|smoke]" >&2; exit 2 ;;
esac
MANIFEST="${LIBS_MANIFEST:-$ROOT/packages/debian-sets/games-libs.json}"
case "$WHAT:${LIBS_MANIFEST:-}" in
  check:?* | smoke:?*) echo "LIBS_MANIFEST: pin and all only (check and smoke are the games set's)" >&2; exit 2 ;;
esac
OUT="${OUT_ROOT:-$ROOT/work/h700-libs}"
# The tree's folder as the manifest records it (tree.path, second_run.path).
TREE_LABEL="${OUT#"$ROOT"/}"
DL="$OUT/downloads"
MESA_INSTALL="${MESA_INSTALL:-$ROOT/work/mesa-build/h700/install}"
MENU_REPO="${MENU_REPO:-${PAPERPLANE_MENU:-$ROOT/../paperplane-menu}}"
CORES_DIR="${CORES_DIR:-$MENU_REPO/out/h700-cores}"
GLVND_TREE="${GLVND_TREE:-$ROOT/work/h700-glvnd}"
H700_RETROARCH="${H700_RETROARCH:-$MENU_REPO/out/h700-retroarch/retroarch}"
V4_RETROARCH="${V4_RETROARCH:-$MENU_REPO/out/retroarch/retroarch}"
# The H700's retroarch.cfg as the menu renders it from its template (scripts/render_frontend.py).
H700_RA_CFG="${H700_RA_CFG:-$MENU_REPO/out/frontend-files/h700/overlay/frontend/paperplane/retroarch.cfg}"

# The container: the glibc SDK with the games set (sdk/glibc, set games: Mesa's; sqv and the keyrings), made offline
# by tools/sdk.py when missing; its base image and snapshot.
BASE_IMAGE="$(python3 -I "$ROOT/tools/sdk.py" get glibc base_image)"
SNAPSHOT="$(python3 -I "$ROOT/tools/sdk.py" get glibc snapshot)"
SNAP="https://snapshot.debian.org/archive"
# The suites come from the manifest (snapshot.suites: archive, suite, keyrings, signing fingerprints; an optional
# date of the suite's own); the games and Ports sets name trixie and trixie-security, the SDK's.

sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }

IMAGE="$(python3 -I "$ROOT/tools/sdk.py" tag glibc games)"
[ -f "$MANIFEST" ] || { echo "missing $MANIFEST" >&2; exit 1; }

ensure_image() { python3 -I "$ROOT/tools/sdk.py" image glibc games >/dev/null; }

CURRENT=""
cleanup() { [ -z "$CURRENT" ] || docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# get <url> <file> [sha256]: <file> from the download cache (tools/fetch.py: PP_DL; the network only for a file
# the cache lacks, never with PP_OFFLINE=1). Packages: their pins. Index files: the manifest's record of them (its
# "index"), when it has one; without (pin, a new manifest) the file is fetched as it is. Either way the container
# checks the index (signature, hashes) before anything is read from it.
get() {
  mkdir -p "$(dirname "$2")"
  python3 -I "$ROOT/tools/fetch.py" get --url "$1" --out "$2" ${3:+--sha256 "$3"}
}

# The manifest's suites, "archive suite date" per line: a suite's own "date" (an older release's snapshot, for
# a library only an older Debian has) or the snapshot's.
manifest_suites() {
  python3 -I - "$MANIFEST" "$SNAPSHOT" <<'HOSTPY'
import json, sys
m = json.load(open(sys.argv[1]))
for s in m["snapshot"]["suites"]:
    print(s["archive"], s["suite"], s.get("date", m["snapshot"].get("date", sys.argv[2])))
HOSTPY
}

# index_sha <suite> <inrelease|packages_xz>: the manifest's recorded SHA-256, empty in pin mode or when there is none.
index_sha() {
  [ "$WHAT" = pin ] && return 0
  python3 -I -c 'import json, sys
i = json.load(open(sys.argv[1])).get("index", {}).get(sys.argv[2], {})
print(i.get("inrelease_sha256", "") if sys.argv[3] == "inrelease" else i.get("packages_xz", {}).get("sha256", ""))' \
    "$MANIFEST" "$1" "$2"
}

fetch_index() {
  local archive suite date
  while read -r archive suite date; do
    get "$SNAP/$archive/$date/dists/$suite/InRelease" "$DL/index/$suite/InRelease" "$(index_sha "$suite" inrelease)"
    get "$SNAP/$archive/$date/dists/$suite/main/binary-arm64/Packages.xz" \
      "$DL/index/$suite/main-binary-arm64-Packages.xz" "$(index_sha "$suite" packages_xz)"
  done < <(manifest_suites)
}

# The set's own manifest (MANIFEST), read on the host: "url sha256" per package.
pins() {
  python3 -I - "$MANIFEST" <<'HOSTPY'
import json, sys
for p in json.load(open(sys.argv[1]))["packages"]:
    if not p.get("url") or not p.get("sha256"):
        sys.exit(f"{p['name']}: no pin yet (run: tools/fetch_debian_set.sh pin)")
    print(p["url"], p["sha256"])
HOSTPY
}

fetch_debs() {
  local url want file
  while read -r url want; do
    get "$url" "$DL/debs/$(basename "$url")" "$want"
  done < <(pins)
}

# The program run in the container (python3 -I, program on stdin).
read_program() {
  cat <<'PY'
import fnmatch, hashlib, io, json, lzma, os, shutil, stat, subprocess, sys, tarfile

MANIFEST_IN, MANIFEST_OUT = "/in/manifest.json", "/res/manifest.json"


def die(msg):
    sys.exit("error: " + msg)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def file_sha256(path):
    with open(path, "rb") as fh:
        return sha256(fh.read())


def load():
    with open(MANIFEST_IN) as fh:
        return json.load(fh)


def save(m):
    with open(MANIFEST_OUT, "w") as fh:
        json.dump(m, fh, indent=2, ensure_ascii=True)
        fh.write("\n")


def fields(block):
    out = {}
    for line in block.split("\n"):
        if line and line[0] not in " \t" and ":" in line:
            key, value = line.split(":", 1)
            out[key] = value.strip()
    return out


def read_index(m):
    """Signed Release (sqv's authenticated output) -> Packages.xz hash -> the stanzas the manifest names."""
    names = {p["name"] for p in m["packages"]} | {p["name"] for p in m.get("not_taken", [])}
    index = {}
    for s in m["snapshot"]["suites"]:
        suite = s["suite"]
        signers = open(f"/res/{suite}.signers").read().split()
        if not set(signers) & set(s["signing_fingerprints"]):
            die(f"{suite}: InRelease not signed by a pinned key (signers {signers})")
        release = open(f"/res/{suite}.Release").read()
        head = fields(release.split("\n\n")[0])
        if head.get("Codename") != suite:
            die(f"{suite}: signed Release names codename {head.get('Codename')}")
        sums, in_sha = {}, False
        for line in release.split("\n"):
            if line.startswith(" ") and in_sha:
                digest, size, name = line.split()
                sums[name] = (digest, int(size))
            elif line:
                in_sha = line.startswith("SHA256:")
        want = sums.get("main/binary-arm64/Packages.xz")
        raw = open(f"/idx/{suite}/main-binary-arm64-Packages.xz", "rb").read()
        if want is None or (sha256(raw), len(raw)) != want:
            die(f"{suite}: Packages.xz does not match the signed Release")
        entries = {}
        for block in lzma.decompress(raw).decode("utf-8").split("\n\n"):
            f = fields(block)
            if f.get("Package") in names:
                entries.setdefault(f["Package"], []).append(f)
        index[suite] = {"release": head, "packages_xz": {"sha256": want[0], "size": want[1]},
                        "signers": sorted(signers), "entries": entries}
    return index


def stanza(index, p):
    for f in index[p["suite"]]["entries"].get(p["name"], []):
        if f["Version"] == p["version"] and f["Architecture"] == p["architecture"]:
            return f
    die(f"{p['name']} {p['version']} {p['architecture']} is not in {p['suite']}'s signed index")


def index_record(m, index):
    out = {}
    for s in m["snapshot"]["suites"]:
        i = index[s["suite"]]
        out[s["suite"]] = {
            "inrelease_url": f"{m['snapshot']['base']}/{s['archive']}/{s.get('date', m['snapshot']['date'])}/dists/{s['suite']}/InRelease",
            "inrelease_sha256": file_sha256(f"/idx/{s['suite']}/InRelease"),
            "release_date": i["release"].get("Date"), "release_version": i["release"].get("Version"),
            "signers": i["signers"], "packages_xz": i["packages_xz"]}
    return out


def other_versions(m, index, p):
    seen = []
    for s in m["snapshot"]["suites"]:
        for f in index[s["suite"]]["entries"].get(p["name"], []):
            if f["Architecture"] == p["architecture"] and f["Version"] != p["version"]:
                seen.append(f"{s['suite']} {f['Version']}")
    return seen


def cmd_pin():
    m = load()
    index = read_index(m)
    for p in m["packages"]:
        f = stanza(index, p)
        archive = next(s["archive"] for s in m["snapshot"]["suites"] if s["suite"] == p["suite"])
        date = next(s.get("date", m["snapshot"]["date"]) for s in m["snapshot"]["suites"] if s["suite"] == p["suite"])
        p["url"] = f"{m['snapshot']['base']}/{archive}/{date}/{f['Filename']}"
        p["sha256"], p["size"], p["source"] = f["SHA256"], int(f["Size"]), f.get("Source", p["name"]).split()[0]
        print(f"pinned {p['name']} {p['version']} {p['sha256']} {p['size']}")
    m["index"] = index_record(m, index)
    save(m)


def verify_pins(m, index):
    for p in m["packages"]:
        f = stanza(index, p)
        if (f["SHA256"], int(f["Size"])) != (p["sha256"], p["size"]) or not p["url"].endswith("/" + f["Filename"]):
            die(f"{p['name']}: the pin differs from the signed index")
        others = other_versions(m, index, p)
        p["index_check"] = {"signed_index": "SHA256, Size and Filename equal the pin",
                            "other_versions_in_index": others}
        print(f"pin ok {p['name']} {p['version']}" + (f" (also in index: {others})" if others else ""))


def safe(name):
    name = name[2:] if name.startswith("./") else name
    name = name.rstrip("/")
    if name in ("", ".") or name.startswith("/") or ".." in name.split("/"):
        return None if name in ("", ".") else die(f"unsafe path {name}")
    return name


def clear(path):
    os.makedirs(path, exist_ok=True)
    for entry in os.listdir(path):
        full = os.path.join(path, entry)
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full)
        else:
            os.unlink(full)


def place_file(dest, name, data, mode, mtime):
    path = os.path.join(dest, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    os.chmod(path, mode)
    os.utime(path, (mtime, mtime))


def place_link(dest, name, target, mtime):
    path = os.path.join(dest, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.symlink(target, path)
    os.utime(path, (mtime, mtime), follow_symlinks=False)


def unpack(m, tree):
    """Writes tree/root and tree/copyright; returns {package: record} and the added links."""
    root, cdir = os.path.join(tree, "root"), os.path.join(tree, "copyright")
    clear(root)
    clear(cdir)
    owner, folded, records, copyrights = {}, {}, {}, {}
    for p in m["packages"]:
        deb = "/debs/" + p["url"].rsplit("/", 1)[1]
        blob = open(deb, "rb").read()
        if sha256(blob) != p["sha256"] or len(blob) != p["size"]:
            die(f"{deb} is not the pinned file")
        info = subprocess.run(["dpkg-deb", "--field", deb, "Package", "Version", "Architecture"],
                              check=True, capture_output=True, text=True).stdout
        f = fields(info)
        if (f["Package"], f["Version"], f["Architecture"]) != (p["name"], p["version"], p["architecture"]):
            die(f"{deb}: control says {f}")
        data = subprocess.run(["dpkg-deb", "--fsys-tarfile", deb], check=True, capture_output=True).stdout
        taken, left, rules_used = [], [], set()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
            for member in tar.getmembers():
                name = safe(member.name)
                if name is None or member.isdir():
                    continue
                if not (member.isfile() or member.issym()):
                    die(f"{p['name']}: {name} is neither a file nor a symlink")
                content = tar.extractfile(member).read() if member.isfile() else None
                if name == f"usr/share/doc/{p['name']}/copyright" and content is not None:
                    copyrights[p["name"]] = content
                # "leave_out_first" (optional): rules read before take, for files inside a folder that
                # take names whole (Python's tests inside usr/lib/python3.13/*).
                first = next((r for r in p.get("leave_out_first", []) if fnmatch.fnmatchcase(name, r["glob"])), None)
                if first is None and any(fnmatch.fnmatchcase(name, g) for g in p["take"]):
                    if name in owner:
                        die(f"{name} is in {owner[name]} and {p['name']}")
                    other = folded.setdefault(name.lower(), name)
                    if other != name:
                        die(f"names differ only by case: {other}, {name}")
                    owner[name] = p["name"]
                    if content is not None:
                        place_file(root, name, content, member.mode & 0o7777, member.mtime)
                        taken.append({"path": name, "size": len(content), "sha256": sha256(content),
                                      "mode": oct(member.mode & 0o7777)})
                    else:
                        if member.linkname.startswith("/"):
                            die(f"{name}: absolute link target {member.linkname}")
                        place_link(root, name, member.linkname, member.mtime)
                        taken.append({"path": name, "link": member.linkname})
                    continue
                rule = first or next((r for r in p["leave_out"] if fnmatch.fnmatchcase(name, r["glob"])), None)
                if rule is None:
                    die(f"{p['name']}: {name} is neither taken nor left out by a rule")
                rules_used.add(rule["glob"])
                entry = {"path": name, "reason": rule["reason"]}
                entry.update({"size": len(content)} if content is not None else {"link": member.linkname})
                left.append(entry)
        for g in p["take"]:
            if not any(fnmatch.fnmatchcase(t["path"], g) for t in taken):
                die(f"{p['name']}: take pattern {g} matched nothing")
        for r in p.get("leave_out_first", []) + p["leave_out"]:
            if r["glob"] not in rules_used:
                die(f"{p['name']}: leave-out pattern {r['glob']} matched nothing")
        records[p["name"]] = {"files": sorted(taken, key=lambda t: t["path"]),
                              "left_out": sorted(left, key=lambda t: t["path"])}
    for p in m["packages"]:
        source = p.get("copyright_from", p["name"])
        if source not in copyrights:
            die(f"{p['name']}: no copyright file in {source}")
        place_file(cdir, f"{p['name']}/copyright", copyrights[source], 0o644, 0)
        records[p["name"]]["copyright"] = {"from": f"usr/share/doc/{source}/copyright",
                                           "size": len(copyrights[source]),
                                           "sha256": sha256(copyrights[source])}
    for link in m.get("added_links", []):
        if link["path"] in owner:
            die(f"added link {link['path']} is already in {owner[link['path']]}")
        resolved = os.path.normpath(os.path.join(os.path.dirname(link["path"]), link["target"]))
        if resolved not in owner:
            die(f"added link {link['path']} points at {resolved}, which no package gave")
        place_link(root, link["path"], link["target"], 0)
    return records


def listing(tree):
    out = []
    for base, dirs, files in os.walk(tree):
        dirs.sort()
        for name in sorted(files + [d for d in dirs if os.path.islink(os.path.join(base, d))]):
            full = os.path.join(base, name)
            rel = os.path.relpath(full, tree)
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                out.append(f"link {rel} -> {os.readlink(full)}")
            else:
                out.append(f"file {rel} {oct(st.st_mode & 0o7777)} {st.st_size} {file_sha256(full)} {int(st.st_mtime)}")
    return out


def cmd_all():
    m = load()
    index = read_index(m)
    verify_pins(m, index)
    m["index"] = index_record(m, index)
    first = unpack(m, "/t/a")
    second = unpack(m, "/t/b")
    if first != second:
        die("the second unpack's records differ from the first's")
    lists = {}
    for run in ("a", "b"):
        lists[run] = listing(f"/t/{run}")
        with open(f"/res/listing-{run}.txt", "w") as fh:
            fh.write("\n".join(lists[run]) + "\n")
    differ = sorted(set(lists["a"]) ^ set(lists["b"]))
    files = links = total = 0
    for p in m["packages"]:
        p.update(first[p["name"]])
        size = sum(t.get("size", 0) for t in p["files"])
        p["taken_bytes"] = size
        files += sum(1 for t in p["files"] if "sha256" in t)
        links += sum(1 for t in p["files"] if "link" in t)
        total += size
    m["tree"] = {"path": os.environ.get("TREE_LABEL", "work/h700-libs") + "/root", "files": files, "links": links + len(m.get("added_links", [])),
                 "bytes": total, "listing_sha256": sha256(("\n".join(lists["a"]) + "\n").encode())}
    m["second_run"] = {"path": os.environ.get("TREE_LABEL", "work/h700-libs") + "/rebuild", "identical": not differ, "differences": differ[:20]}
    save(m)
    print(f"tree: {files} files, {m['tree']['links']} links, {total} bytes; second unpack identical: {not differ}")
    if differ:
        die("the two unpacks differ")


INTERESTING = ("iconv_open", "getaddrinfo", "gethostbyname", "getpwnam", "getpwuid", "getgrnam",
               "dlopen", "setlocale", "newlocale")


def elf_needs(path):
    """DT_NEEDED and selected undefined dynamic symbols, from readelf (the ELF tables as data)."""
    dyn = subprocess.run(["readelf", "-dW", path], capture_output=True, text=True).stdout
    needed = [line.split("[", 1)[1].rstrip("]") for line in dyn.splitlines() if "(NEEDED)" in line]
    syms = subprocess.run(["readelf", "--dyn-syms", "-W", path], capture_output=True, text=True).stdout
    und = set()
    for line in syms.splitlines():
        parts = line.split()
        if len(parts) >= 8 and parts[6] == "UND":
            und.add(parts[7].split("@")[0])
    return needed, sorted(s for s in und if s in INTERESTING)


def build_root(chk):
    """The tree + glvnd's set + Mesa's runtime files + the consumers, in chk. Returns [(group, path in root)]."""
    shutil.copytree("/t/root", chk, symlinks=True)
    libdir = os.path.join(chk, "usr/lib/aarch64-linux-gnu")
    consumers = []
    # glvnd's run-time set, as the H700 builder stages it with the games set: no file in both.
    for base, _, files in os.walk("/g/root"):
        for name in sorted(files):
            src = os.path.join(base, name)
            rel = os.path.relpath(src, "/g/root")
            dst = os.path.join(chk, rel)
            if os.path.exists(dst) or os.path.islink(dst):
                die(f"glvnd's {rel} is also in the library tree")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.islink(src):
                os.symlink(os.readlink(src), dst)
            else:
                shutil.copy2(src, dst)
                consumers.append(("glvnd", "/" + rel))
    mesa_lib = "/mesa/usr/lib/aarch64-linux-gnu"
    for name in sorted(os.listdir(mesa_lib)):
        src = os.path.join(mesa_lib, name)
        if name in ("pkgconfig",):
            continue
        dst = os.path.join(libdir, name)
        if os.path.exists(dst) or os.path.islink(dst):
            die(f"Mesa's {name} is also in the library tree")
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dst, symlinks=True)
        elif os.path.islink(src):
            os.symlink(os.readlink(src), dst)
        else:
            shutil.copy2(src, dst)
    for base, _, files in os.walk(mesa_lib):
        for name in sorted(files):
            full = os.path.join(base, name)
            if "/pkgconfig" not in full and not os.path.islink(full):
                consumers.append(("mesa", "/usr/lib/aarch64-linux-gnu/" + os.path.relpath(full, mesa_lib)))
    # Mesa's glvnd vendor file (usr/share/glvnd/egl_vendor.d/50_mesa.json), which glvnd's libEGL reads.
    if os.path.isdir("/mesa/usr/share/glvnd"):
        shutil.copytree("/mesa/usr/share/glvnd", os.path.join(chk, "usr/share/glvnd"), symlinks=True)
    os.makedirs(os.path.join(chk, "cores"))
    for name in sorted(os.listdir("/cores")):
        if name.endswith(".so"):
            shutil.copy2(os.path.join("/cores", name), os.path.join(chk, "cores", name))
            consumers.append(("cores", "/cores/" + name))
    os.makedirs(os.path.join(chk, "retroarch"))
    shutil.copy2("/ra/retroarch", os.path.join(chk, "retroarch/retroarch"))
    consumers.append(("retroarch", "/retroarch/retroarch"))
    if os.path.exists("/v4/retroarch"):
        os.makedirs(os.path.join(chk, "v4"))
        shutil.copy2("/v4/retroarch", os.path.join(chk, "v4/retroarch"))
        consumers.append(("v4-retroarch", "/v4/retroarch"))
    return consumers


def enter_root():
    os.chroot("/chk")
    os.chdir("/")


def cmd_check():
    m = load()
    chk = "/chk"
    consumers = build_root(chk)
    # The loader runs inside the root (os.chroot in the child, then exec), so the tracing variables
    # reach only it, not a chroot program.
    env = {"LD_TRACE_LOADED_OBJECTS": "1", "LD_WARN": "yes", "LD_BIND_NOW": "yes"}

    results, report = [], []
    for group, path in consumers:
        needed, interesting = elf_needs(chk + path)
        run = subprocess.run(["/lib/ld-linux-aarch64.so.1", path], env=env, capture_output=True, text=True,
                             preexec_fn=enter_root)
        text = (run.stdout + run.stderr).splitlines()
        missing = sorted({l.split("=>")[0].strip() for l in text if "not found" in l and "version" not in l})
        versions = sorted({l.strip() for l in text if "version `" in l})
        undefined = sorted({l.strip() for l in text if "undefined symbol" in l})
        resolved = {}
        for l in text:
            if "=>" in l and "not found" not in l:
                left, right = l.split("=>", 1)
                resolved[left.strip()] = right.split("(")[0].strip()
        results.append({"group": group, "path": path, "needed": needed, "exit": run.returncode,
                        "missing": missing, "version_errors": versions, "undefined": undefined,
                        "resolved": resolved, "imports_of_note": interesting})
        report.append(f"== {group} {path} exit {run.returncode}")
        report.extend("   " + l for l in text)
    with open("/out/check-report.txt", "w") as fh:
        fh.write("\n".join(report) + "\n")
    with open("/out/check.json", "w") as fh:
        json.dump(results, fh, indent=2)
    summary = {}
    for group in ("glvnd", "mesa", "cores", "retroarch", "v4-retroarch"):
        rows = [r for r in results if r["group"] == group]
        summary[group] = {
            "objects": len(rows),
            "all_resolved": all(not r["missing"] and not r["version_errors"] and not r["undefined"] and r["exit"] == 0 for r in rows),
            "missing": sorted({n for r in rows for n in r["missing"]}),
            "version_errors": sorted({v for r in rows for v in r["version_errors"]}),
            "undefined": sorted({u for r in rows for u in r["undefined"]}),
            "libraries_used": sorted({os.path.basename(v) for r in rows for v in r["resolved"].values()}),
            "imports_of_note": sorted({s for r in rows for s in r["imports_of_note"]}),
        }
    m["check"] = {
        "method": "In the container, a root made only of work/h700-libs/root plus glvnd's run-time set "
                  "(work/h700-glvnd/root), Mesa's runtime files and its glvnd vendor file "
                  "(usr/lib/aarch64-linux-gnu of its install, no pkgconfig) and the consumers; each consumer "
                  "traced by /lib/ld-linux-aarch64.so.1 run inside that root (chroot) with LD_TRACE_LOADED_OBJECTS=1 "
                  "LD_WARN=yes LD_BIND_NOW=yes (what ldd -r does): every DT_NEEDED found, every needed "
                  "symbol version provided, every symbol bound. No /etc/ld.so.cache: the loader's default "
                  "path, as on the device.",
        "consumers": {"glvnd": "work/h700-glvnd/root", "mesa": "work/mesa-build/h700/install", "cores": "paperplane-menu/out/h700-cores",
                      "retroarch": "paperplane-menu/out/h700-retroarch/retroarch (the H700 ship build)",
                      "v4-retroarch": "paperplane-menu/out/retroarch/retroarch (the V4's ship build)"},
        "summary": summary,
        "per_object": [{k: r[k] for k in ("group", "path", "needed", "missing", "version_errors", "undefined")}
                       for r in results],
    }
    save(m)
    for group, s in summary.items():
        print(f"{group}: {s['objects']} objects, all resolved: {s['all_resolved']}, missing {s['missing']}, "
              f"version errors {len(s['version_errors'])}, undefined {len(s['undefined'])}")


# core, test program, seconds, whether a frame is expected under null video (Snes9x draws none).
SMOKE_CORES = (("gpsp_libretro.so", "test.gba", 3, True), ("gambatte_libretro.so", "test.gb", 2, True),
               ("fceumm_libretro.so", "test.nes", 2, True), ("snes9x_libretro.so", "test.sfc", 3, False),
               ("picodrive_libretro.so", "test.md", 3, True),
               ("pcsx_rearmed_libretro.so", "test.exe", 3, True), ("mednafen_pce_fast_libretro.so", "test.pce", 2, True),
               ("race_libretro.so", "test.ngp", 2, True), ("mednafen_wswan_libretro.so", "test.wsc", 2, True),
               ("potator_libretro.so", "test.sv", 2, True),
               ("fbneo_libretro.so", "pptest.zip", 2, True), ("stella_libretro.so", "test.a26", 2, True),
               ("handy_libretro.so", "test.lnx", 2, True),
               ("pokemini_libretro.so", "test.min", 2, True), ("fake08_libretro.so", "test.p8", 3, True),
               ("mgba_libretro.so", "test.gba", 3, True))


def cmd_smoke():
    import signal, time
    m = load()
    chk = "/chk"
    build_root(chk)
    for d in ("w/home", "w/saves", "w/states", "w/bios", "tmp", "dev", "roms"):
        os.makedirs(os.path.join(chk, d), exist_ok=True)
    os.chmod(os.path.join(chk, "tmp"), 0o1777)
    for name, major, minor in (("null", 1, 3), ("zero", 1, 5), ("urandom", 1, 9)):
        os.mknod(os.path.join(chk, "dev", name), 0o666 | stat.S_IFCHR, os.makedev(major, minor))
    for name in os.listdir("/roms"):
        shutil.copy2(os.path.join("/roms", name), os.path.join(chk, "roms", name))
    shutil.copy2("/cfg/retroarch.cfg", os.path.join(chk, "w/cfg"))
    base = ['savefile_directory = "/w/saves"', 'savestate_directory = "/w/states"', 'system_directory = "/w/bios"',
            'core_options_path = "/w/core-options.cfg"', 'libretro_directory = "/cores"', 'video_driver = "null"',
            'video_context_driver = ""', 'input_joypad_driver = "null"']
    open(os.path.join(chk, "w/null"), "w").write("\n".join(base + ['audio_driver = "null"']) + "\n")
    open(os.path.join(chk, "w/alsa"), "w").write("\n".join(base + ['audio_driver = "alsa"', 'audio_device = ""']) + "\n")
    open(os.path.join(chk, "w/runtime"), "w").write('video_refresh_rate = "60.0"\n')
    env = {"HOME": "/w/home", "PATH": "/retroarch", "TZ": "UTC"}
    out, ok = [], True

    def run(args, seconds=None):
        log = open("/out/smoke-last.log", "w+")
        p = subprocess.Popen(["/retroarch/retroarch"] + args, env=env, stdout=log, stderr=subprocess.STDOUT,
                             preexec_fn=enter_root)
        early = False
        if seconds is None:
            p.wait(30)
        else:
            time.sleep(seconds)
            early = p.poll() is not None
            if not early:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                    out.append("  did not stop on SIGTERM")
        log.seek(0)
        return p.returncode, early, log.read()

    rc, _, text = run(["--version"])
    out.append(f"--version rc={rc}: " + " | ".join(l for l in text.splitlines() if l.strip())[:300])
    ok &= rc == 0
    rc, _, text = run(["--features"])
    out.append(f"--features rc={rc}:")
    out.extend("  " + l for l in text.splitlines() if l.strip())
    ok &= rc == 0
    cfg = ["--verbose", "--config", "/w/cfg", "--appendconfig", "/w/runtime|/w/null"]
    for core, rom, seconds, frame in SMOKE_CORES:
        rc, early, text = run(cfg + ["-L", "/cores/" + core, "/roms/" + rom], seconds)
        main, first = text.count("PP_TIMING ra_main"), text.count("PP_TIMING ra_first_frame")
        good = rc == 0 and not early and main == 1 and (first == 1 or not frame)
        ok &= good
        out.append(f"{'ok  ' if good else 'FAIL'} {core} {rom} rc={rc} early_exit={early} ra_main={main} ra_first_frame={first}")
        if not good:
            out.extend("    " + l for l in text.splitlines()[-8:])
    rc, early, text = run(cfg + ["--menu"], 2)
    good = rc == 0 and not early
    ok &= good
    out.append(f"{'ok  ' if good else 'FAIL'} menu, no content rc={rc}")
    # ALSA: the driver as configured on the device (alsa, default device), no sound hardware here.
    alsa = ["--verbose", "--config", "/w/cfg", "--appendconfig", "/w/runtime|/w/alsa", "-L",
            "/cores/gpsp_libretro.so", "/roms/test.gba"]
    for label in ("with usr/share/alsa", "without usr/share/alsa"):
        if label.startswith("without"):
            os.rename(os.path.join(chk, "usr/share/alsa"), os.path.join(chk, "usr/share/alsa-hidden"))
        rc, early, text = run(alsa, 3)
        out.append(f"ALSA, {label}: rc={rc} early_exit={early}")
        out.extend("    " + l for l in text.splitlines() if "alsa" in l.lower() or "audio" in l.lower())
    os.rename(os.path.join(chk, "usr/share/alsa-hidden"), os.path.join(chk, "usr/share/alsa"))
    out.append("SMOKE-OK" if ok else "SMOKE-FAILED")
    with open("/out/smoke.txt", "w") as fh:
        fh.write("\n".join(out) + "\n")
    print("\n".join(out))
    m["smoke"] = {
        "method": "In the container, the check's root (the tree, glvnd's run-time set, Mesa's runtime files, the H700 RetroArch, the "
                  "H700 cores, nothing else) plus /dev/null, /dev/zero, /dev/urandom, generated test programs and "
                  "the H700's retroarch.cfg; RetroArch started inside it (chroot) with the null video, audio and "
                  "joypad drivers, stopped by SIGTERM. Then the alsa driver with and without usr/share/alsa.",
        "result": "SMOKE-OK" if ok else "SMOKE-FAILED",
        "lines": [l for l in out if l.startswith(("ok", "FAIL", "--version", "--features", "ALSA", "SMOKE"))],
    }
    save(m)
    if not ok:
        sys.exit(1)


{"pin": cmd_pin, "all": cmd_all, "check": cmd_check, "smoke": cmd_smoke}[sys.argv[1]]()
PY
}

# sqv over each suite's InRelease, with the keyrings the manifest names for it, into $OUT/run.
VERIFY_SH='set -euo pipefail
for suite in $SUITE_NAMES; do
  keys=$(python3 -I -c "import json,sys; m=json.load(open(\"/in/manifest.json\")); print(\" \".join(\"--keyring=/usr/share/keyrings/\"+k for s in m[\"snapshot\"][\"suites\"] if s[\"suite\"]==sys.argv[1] for k in s[\"keyrings\"]))" "$suite")
  rm -f "/res/$suite.Release" "/res/$suite.signers"
  sqv $keys --cleartext --output "/res/$suite.Release" "/idx/$suite/InRelease" > "/res/$suite.signers"
  echo "$suite: InRelease signed by $(tr "\n" " " < "/res/$suite.signers")($(sqv --version | head -1))"
done
dpkg -l debian-archive-keyring | tail -1 | awk "{print \"keyring package:\", \$2, \$3}"
python3 -I - "$@"'

suite_names() { local archive suite date out=""; while read -r archive suite date; do out="$out $suite"; done < <(manifest_suites); echo "$out"; }

ensure_image
mkdir -p "$OUT/run" "$OUT/root" "$OUT/copyright" "$OUT/rebuild" "$DL/debs"

case "$WHAT" in
  pin)
    fetch_index
    CURRENT="pp-h700-libs-pin-$$"
    read_program | docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
      -v "$MANIFEST:/in/manifest.json:ro" -v "$DL/index:/idx:ro" -v "$OUT/run:/res" \
      -e SUITE_NAMES="$(suite_names)" -e LC_ALL=C.UTF-8 "$IMAGE" bash -c "$VERIFY_SH" _ pin
    CURRENT=""
    cp "$OUT/run/manifest.json" "$MANIFEST"
    ;;
  all)
    fetch_index
    fetch_debs
    CURRENT="pp-h700-libs-unpack-$$"
    read_program | docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
      -v "$MANIFEST:/in/manifest.json:ro" -v "$DL/index:/idx:ro" -v "$DL/debs:/debs:ro" -v "$OUT/run:/res" \
      -v "$OUT/root:/t/a/root" -v "$OUT/copyright:/t/a/copyright" -v "$OUT/rebuild:/t/b" \
      -e SUITE_NAMES="$(suite_names)" -e TREE_LABEL="$TREE_LABEL" -e LC_ALL=C.UTF-8 "$IMAGE" bash -c "$VERIFY_SH" _ all \
      | tee "$OUT/run/all.log"
    CURRENT=""
    cp "$OUT/run/manifest.json" "$MANIFEST"
    ;;
  check | smoke)
    for need in "$OUT/root/usr/lib/aarch64-linux-gnu/libc.so.6" "$MESA_INSTALL/usr/lib/aarch64-linux-gnu" "$CORES_DIR" \
      "$GLVND_TREE/root/usr/lib/aarch64-linux-gnu/libEGL.so.1" \
      "$H700_RETROARCH"; do
      [ -e "$need" ] || { echo "missing $need" >&2; exit 1; }
    done
    EXTRA=()
    if [ "$WHAT" = check ]; then
      [ -f "$V4_RETROARCH" ] && EXTRA=(-v "$V4_RETROARCH:/v4/retroarch:ro")
    else
      [ -f "$H700_RA_CFG" ] || { echo "missing $H700_RA_CFG" >&2; exit 1; }
      # Test programs written from scratch by the menu repository's generator (no game data).
      rm -rf "$OUT/smoke/roms"
      python3 -I "$MENU_REPO/tests/make_test_roms.py" "$OUT/smoke/roms" >/dev/null
      EXTRA=(-v "$OUT/smoke/roms:/roms:ro" -v "$H700_RA_CFG:/cfg/retroarch.cfg:ro")
    fi
    mkdir -p "$OUT/$WHAT"
    CURRENT="pp-h700-libs-$WHAT-$$"
    read_program | docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
      -v "$MANIFEST:/in/manifest.json:ro" -v "$OUT/root:/t/root:ro" -v "$GLVND_TREE/root:/g/root:ro" -v "$MESA_INSTALL:/mesa:ro" \
      -v "$CORES_DIR:/cores:ro" -v "$H700_RETROARCH:/ra/retroarch:ro" ${EXTRA[@]+"${EXTRA[@]}"} \
      -v "$OUT/$WHAT:/out" -v "$OUT/run:/res" -e LC_ALL=C.UTF-8 "$IMAGE" python3 -I - "$WHAT" | tee "$OUT/$WHAT/$WHAT.log"
    CURRENT=""
    cp "$OUT/run/manifest.json" "$MANIFEST"
    ;;
esac
