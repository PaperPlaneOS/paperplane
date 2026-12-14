#!/usr/bin/env python3
"""The build cache: packages built from their recipes (packages/<name>/package.json) in an SDK. Run with python3 -I.

  python3 -I tools/pkg.py path PKG OUTPUT       the output's file in the build cache (the package built when missing)
  python3 -I tools/pkg.py build PKG...          each package built when missing; its outputs checked against their pins
  python3 -I tools/pkg.py build --again PKG...  built again into a scratch folder, its outputs compared byte for byte
                                                with the cache's entry (made first when missing): reproducibility
  python3 -I tools/pkg.py run PKG --out DIR [--env NAME=VALUE]...   one build into DIR, never cached (test variants)
  python3 -I tools/pkg.py key PKG               the build cache key (nothing is built)
  python3 -I tools/pkg.py check [PKG...]        the locks (tools/locks.py check), whether the cache holds each package,
                                                and its outputs against the pins
  python3 -I tools/pkg.py list                  every package with a build: name, key, whether it is cached
  python3 -I tools/pkg.py file PKG PATH         a file of a package without a build (packages/linux-firmware), by
                                                its upstream path: its entry in the download cache
  python3 -I tools/pkg.py listing DIR           a Debian set tree's listing SHA-256 (tree_listing; the menu checks
                                                PaperPlane's glvnd trees with it)

PKG is a package's name, or NAME:CHIP for a package built per chip (its recipe's build.chips: retroarch:h700).

The cache is $PP_CACHE/build/<key>/ (default ~/.cache/paperplane), one folder per build: the outputs, build.json (what
the key was made from) and build.log. An entry is never changed or removed: new inputs make a new key. The key is the
SHA-256 of the recipe, every input file, every source's pin, the SDK image's name, the platform, the build's
environment and RUNNER, so a comment edit in a recipe or script just rebuilds.

A recipe's build:
  "build": {"sdk": "musl", "set": "ssh", "script": "packages/<name>/build.sh", "shell": "sh",
            "inputs": [repository paths, files or folders], "env": {NAME: VALUE}, "tmpfs": "/build:rw,exec,size=3g",
            "outputs": [file names the script writes into /out]}
with optional "chips" (a build per chip, each with its values in the environment) and "deps" (other builds' products,
checked and mounted read-only at /deps/NAME), and its sources ("source" or "sources": download pins, or a "from"
reference to a pin kept elsewhere). The script runs as `<shell> /in/<script>` in tools/sdk.py's image with --network
none: /dl holds the sources, /in the inputs (both read-only), /out the outputs; JOBS is never part of the key.

An output whose hash differs from its lock (locks/, tools/locks.py) is kept in the cache and reported; the image
builder refuses it. Downloaded sources are only read inside the container.
"""
import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import stat
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import fetch  # noqa: E402
import locks as lockfiles  # noqa: E402  (tools/locks.py; locks() below is a package's pins)
import sdk  # noqa: E402

# The way a build runs (the docker run line, the folders, the environment). Changed by hand when that changes, so
# every key changes with it.
RUNNER = "pkg-1"
# A build's chip and its products of other builds are in the key only for a recipe that has them (build.chips,
# build.deps), so every other package keeps its key.
LOCK_DIRS = ("chips", "manifest", "packages")


class PkgError(Exception):
    pass


def cache_root() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("PP_CACHE") or "~/.cache/paperplane"))


def build_dir() -> str:
    return os.path.join(cache_root(), "build")


def sha256_file(path: str) -> str:
    return fetch.sha256_file(path)


# --------------------------------------------------------------- recipes ---

def recipe_path(name: str, root: str = ROOT) -> str:
    return os.path.join(root, "packages", name, "package.json")


def split_target(target: str) -> tuple:
    """(name, chip) of a target: NAME or NAME:CHIP (chip None)."""
    name, sep, chip = target.partition(":")
    if not name or (sep and not chip):
        raise PkgError(f"{target}: a package is NAME or NAME:CHIP")
    return name, chip or None


def chips_of(recipe: dict) -> list:
    """The chips a recipe builds for (its build.chips), or [] for a recipe built once."""
    return sorted((recipe.get("build") or {}).get("chips") or {})


def load(target: str, root: str = ROOT) -> dict:
    """The recipe of a target (NAME or NAME:CHIP). A recipe with build.chips needs a chip it names; one without takes
    none."""
    name, chip = split_target(target)
    path = recipe_path(name, root)
    if not os.path.isfile(path):
        raise PkgError(f"no package {name} (packages/{name}/package.json)")
    with open(path) as fh:
        recipe = json.load(fh)
    build = recipe.get("build")
    if not isinstance(build, dict):
        raise PkgError(f"packages/{name}/package.json has no build")
    for key in ("sdk", "script", "outputs"):
        if not build.get(key):
            raise PkgError(f"packages/{name}/package.json: build needs {key}")
    outs = build["outputs"]
    if not (isinstance(outs, list) and all(isinstance(o, str) and o and "/" not in o and o != "build.json"
                                           for o in outs)):
        raise PkgError(f"packages/{name}/package.json: build.outputs must be file names")
    chips = build.get("chips")
    if chips is not None and not (isinstance(chips, dict) and chips and all(isinstance(v, dict) for v in chips.values())):
        raise PkgError(f"packages/{name}/package.json: build.chips is {{CHIP: {{NAME: VALUE}}}}")
    if chips and chip not in chips:
        raise PkgError(f"{name} is built per chip: {name}:CHIP, CHIP one of {', '.join(sorted(chips))}")
    if not chips and chip:
        raise PkgError(f"{name} is not built per chip (no build.chips): {name}, not {target}")
    return recipe


def _dotted(doc, path: str, where: str):
    node = doc
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            raise PkgError(f"{where}: no {path}")
        node = node[part]
    return node


def sources(recipe: dict, root: str = ROOT) -> list:
    """The recipe's source pins, references resolved: [{file, urls, sha256, size, tree, strip}]."""
    raw = recipe.get("sources")
    if raw is None:
        raw = [recipe["source"]] if isinstance(recipe.get("source"), dict) else []
    out = []
    for s in raw:
        where = recipe.get("name", "?")
        if "from" in s:
            with open(os.path.join(root, s["from"])) as fh:
                pin = _dotted(json.load(fh), s["key"], s["from"])
            where = f"{s['from']} {s['key']}"
        else:
            pin = s
        url = pin.get("url") or pin.get("upstream")
        urls = [u for u in [url, pin.get("mirror_url")] + list(pin.get("mirrors") or []) if isinstance(u, str)]
        file = pin.get("file") or os.path.basename(url or "")
        if not (urls and file and "/" not in file and (fetch.HEX64.fullmatch(str(pin.get("sha256", "")))
                                                       or pin.get("tree"))):
            raise PkgError(f"{where}: a source needs file, url and sha256 (or tree)")
        out.append({"file": file, "urls": urls, "sha256": pin.get("sha256"), "size": pin.get("size", pin.get("bytes")),
                    "tree": pin.get("tree"), "strip": pin.get("strip", 1)})
    names = [s["file"] for s in out]
    if len(names) != len(set(names)):
        raise PkgError(f"{recipe.get('name')}: two sources with one file name")
    return out


def tree_listing(top: str) -> str:
    """The SHA-256 of a Debian set tree's listing (its root/ and copyright/ under top), as tools/fetch_debian_set.sh
    records it (listing_sha256): every file's path, mode, size, SHA-256 and time, every link's target. The host's
    own files (locks.HOST_FILES) are not part of a tree. The menu's checks of the same trees run this too (listing)."""
    out = []
    for base, dirs, files in os.walk(top):
        if base == top:
            dirs[:] = [d for d in dirs if d in ("root", "copyright")]
            files = []
        dirs.sort()
        files = [f for f in files if f not in lockfiles.HOST_FILES]
        for name in sorted(files + [d for d in dirs if os.path.islink(os.path.join(base, d))]):
            full = os.path.join(base, name)
            st = os.lstat(full)
            rel = os.path.relpath(full, top)
            if stat.S_ISLNK(st.st_mode):
                out.append(f"link {rel} -> {os.readlink(full)}")
            else:
                out.append(f"file {rel} {oct(st.st_mode & 0o7777)} {st.st_size} {sha256_file(full)} {int(st.st_mtime)}")
    return hashlib.sha256(("\n".join(out) + "\n").encode()).hexdigest()


def deps(recipe: dict, root: str = ROOT) -> list:
    """The recipe's products of other builds (build.deps), resolved: [{as, path, sha256 | listing_sha256}]. The pins
    are read with their locks (tools/locks.py)."""
    out = []
    for d in (recipe["build"].get("deps") or []):
        if not (isinstance(d, dict) and d.get("from") and d.get("key") and isinstance(d.get("as"), str)
                and d["as"] and "/" not in d["as"]):
            raise PkgError(f"{recipe.get('name')}: a dep is {{from, key, as}}")
        try:
            doc = lockfiles.read(root, d["from"])
        except (OSError, lockfiles.LockError) as exc:
            raise PkgError(f"{recipe.get('name')}: dep {d['as']}: {exc}") from None
        pin = _dotted(doc, d["key"], d["from"])
        rel = pin.get("path") if isinstance(pin, dict) else None
        if not isinstance(rel, str) or rel.startswith("/") or ".." in rel.split("/"):
            raise PkgError(f"{d['from']} {d['key']}: a dep names a repository path")
        if fetch.HEX64.fullmatch(str(pin.get("sha256", ""))):
            out.append({"as": d["as"], "path": rel, "sha256": pin["sha256"]})
        elif fetch.HEX64.fullmatch(str(pin.get("listing_sha256", ""))) and rel.endswith("/root"):
            out.append({"as": d["as"], "path": rel, "listing_sha256": pin["listing_sha256"]})
        else:
            raise PkgError(f"{d['from']} {d['key']}: a dep is a file with sha256 or a tree (…/root) with "
                           f"listing_sha256")
    if len({d["as"] for d in out}) != len(out):
        raise PkgError(f"{recipe.get('name')}: two deps with one name")
    return out


def check_deps(recipe: dict, root: str = ROOT) -> list:
    """Each dep's file or tree checked against its pin; [(name, absolute path)] to mount."""
    out = []
    for d in deps(recipe, root):
        path = os.path.join(root, d["path"])
        if "sha256" in d:
            if not os.path.isfile(path) or sha256_file(path) != d["sha256"]:
                raise PkgError(f"{recipe['name']}: dep {d['as']}: {d['path']} is missing or not the pinned file "
                               f"({d['sha256'][:12]})")
        elif not os.path.isdir(path) or tree_listing(os.path.dirname(path)) != d["listing_sha256"]:
            raise PkgError(f"{recipe['name']}: dep {d['as']}: {d['path']} is missing or not the pinned tree "
                           f"(listing {d['listing_sha256'][:12]})")
        out.append((d["as"], path))
    return out


def input_files(recipe: dict, root: str = ROOT) -> list:
    """Every input file (the script included), as repository paths, sorted."""
    build = recipe["build"]
    rels = list(build.get("inputs") or []) + [build["script"]]
    files = set()
    for rel in rels:
        if rel.startswith("/") or ".." in rel.split("/"):
            raise PkgError(f"{recipe.get('name')}: input {rel} is not a repository path")
        path = os.path.join(root, rel)
        if os.path.isdir(path):
            for dp, dn, fn in os.walk(path):
                dn.sort()
                for n in fn:
                    if n not in lockfiles.HOST_FILES:
                        files.add(os.path.relpath(os.path.join(dp, n), root))
        elif os.path.isfile(path):
            files.add(rel)
        else:
            raise PkgError(f"{recipe.get('name')}: input {rel} is missing")
    return sorted(files)


def key_doc(target: str, root: str = ROOT, env: dict = None) -> dict:
    recipe = load(target, root)
    name, chip = split_target(target)
    build = recipe["build"]
    with open(recipe_path(name, root), "rb") as fh:
        recipe_sha = hashlib.sha256(fh.read()).hexdigest()
    _folder, spec = sdk.load(build["sdk"])
    values = dict(build.get("env") or {})
    if chip:
        values.update(build["chips"][chip])
    values.update(env or {})
    doc = {
        "runner": RUNNER,
        "package": name,
        "recipe": recipe_sha,
        "inputs": {rel: sha256_file(os.path.join(root, rel)) for rel in input_files(recipe, root)},
        "sources": [{"file": s["file"], "sha256": s["sha256"], "tree": s["tree"]} for s in sources(recipe, root)],
        "sdk": sdk.tag(build["sdk"], build.get("set")),
        "platform": spec["platform"],
        "env": values,
        "tmpfs": build.get("tmpfs"),
        "shell": build.get("shell", "sh"),
    }
    if chip:
        doc["chip"] = chip
    if build.get("deps"):
        doc["deps"] = [{k: v for k, v in d.items() if k != "path"} for d in deps(recipe, root)]
    return doc


def key_of(doc: dict) -> str:
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def key(target: str, root: str = ROOT) -> str:
    return key_of(key_doc(target, root))


# ----------------------------------------------------------------- locks ---

def _walk_pins(node, rel, path, out):
    if isinstance(node, dict):
        if isinstance(node.get("package"), str) and isinstance(node.get("output"), str) and \
                fetch.HEX64.fullmatch(str(node.get("sha256", ""))):
            out.append({"package": node["package"], "chip": node.get("chip"), "output": node["output"],
                        "sha256": node["sha256"], "bytes": node.get("bytes"),
                        "where": f"{rel}:{'.'.join(map(str, path))}"})
        for k, v in node.items():
            _walk_pins(v, rel, path + [k], out)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _walk_pins(v, rel, path + [i], out)


def pins(root: str = ROOT) -> list:
    """Every output pin (package, output, sha256) in chips/, manifest/ and packages/, each file with its lock."""
    out = []
    for top in LOCK_DIRS:
        for dp, dn, fn in os.walk(os.path.join(root, top)):
            dn.sort()
            for n in sorted(fn):
                if n.endswith(".json"):
                    rel = os.path.relpath(os.path.join(dp, n), root)
                    with open(os.path.join(dp, n)) as fh:
                        try:
                            doc = json.load(fh)
                        except ValueError:
                            continue
                    try:
                        doc = lockfiles.merged(doc, root, rel)
                    except lockfiles.LockError as exc:
                        raise PkgError(str(exc))
                    _walk_pins(doc, rel, [], out)
    return out


def locks(target: str, root: str = ROOT) -> dict:
    """{output: (sha256, bytes, [where])} for the target (a package, or a package's chip: the pins that name that
    chip); two pins of one output that disagree are refused."""
    name, chip = split_target(target)
    out = {}
    for p in pins(root):
        if p["package"] != name or p["chip"] != chip:
            continue
        have = out.get(p["output"])
        if have and (have[0] != p["sha256"] or (p["bytes"] is not None and have[1] not in (None, p["bytes"]))):
            raise PkgError(f"{name} {p['output']}: {have[2][0]} and {p['where']} pin it differently")
        if have:
            have[2].append(p["where"])
        else:
            out[p["output"]] = (p["sha256"], p["bytes"], [p["where"]])
    return out


def check_locks(name: str, folder: str, root: str = ROOT) -> list:
    """Each pinned output of the target (NAME or NAME:CHIP) in folder against its pin: a list of differences (empty
    when all match)."""
    bad = []
    for out, (sha, size, where) in sorted(locks(name, root).items()):
        path = os.path.join(folder, out)
        if not os.path.isfile(path):
            bad.append(f"{name} {out}: not an output of the build (pinned in {where[0]})")
            continue
        got = sha256_file(path)
        if got != sha or (size is not None and os.path.getsize(path) != size):
            bad.append(f"{name} {out}: {got[:12]} ({os.path.getsize(path)} bytes), pinned {sha[:12]} "
                       f"({size} bytes) in {where[0]}")
    return bad


# ----------------------------------------------------------------- builds ---

def _stage_sources(recipe: dict, root: str, dl: str) -> None:
    os.makedirs(dl, exist_ok=True)
    for s in sources(recipe, root):
        out = os.path.join(dl, s["file"])
        try:
            if s["tree"]:
                fetch.get_tree(out, s["urls"], s["tree"], s["sha256"], s["strip"])
            else:
                fetch.get(out, s["urls"], s["sha256"], s["size"])
        except fetch.FetchError as exc:
            raise PkgError(f"{recipe['name']}: {exc}") from None


def _stage_inputs(recipe: dict, root: str, folder: str) -> None:
    for rel in input_files(recipe, root):
        dst = os.path.join(folder, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        fetch.clone(os.path.join(root, rel), dst)
        os.chmod(dst, 0o644 if not os.access(os.path.join(root, rel), os.X_OK) else 0o755)


def _jobs() -> str:
    return os.environ.get("PP_JOBS") or str(os.cpu_count() or 4)


def run_build(name: str, out: str, root: str = ROOT, env: dict = None, log=None, outputs: bool = True) -> dict:
    """One build of the package into the empty folder out (made here), its outputs checked to be there (unless
    outputs is False: tools/pkg.py run, for a script's other modes). Returns the key's document."""
    recipe = load(name, root)
    build = recipe["build"]
    doc = key_doc(name, root, env)
    mounts = check_deps(recipe, root)
    image = sdk.build(build["sdk"], build.get("set"))
    label = name.replace(":", "-")
    scratch = tempfile.mkdtemp(prefix=f"pp-pkg-{label}-")
    container = f"pp-pkg-{label}-{os.getpid()}"
    try:
        dl, inp = os.path.join(scratch, "dl"), os.path.join(scratch, "in")
        _stage_sources(recipe, root, dl)
        os.makedirs(inp)
        _stage_inputs(recipe, root, inp)
        os.makedirs(out, exist_ok=True)
        if os.listdir(out):
            raise PkgError(f"{out} is not empty")
        args = ["docker", "run", "--rm", "--name", container, "--pull=never", "--platform", doc["platform"],
                "--network", "none", "-v", f"{dl}:/dl:ro", "-v", f"{inp}:/in:ro", "-v", f"{out}:/out",
                "-e", f"JOBS={_jobs()}"]
        for dep, path in mounts:
            args += ["-v", f"{path}:/deps/{dep}:ro"]
        if build.get("tmpfs"):
            args += ["--tmpfs", build["tmpfs"]]
        for k, v in sorted(doc["env"].items()):
            args += ["-e", f"{k}={v}"]
        args += [image, doc["shell"], "/in/" + build["script"]]
        logf = log or sys.stderr
        print(f"== building {name} in {image}", file=sys.stderr, flush=True)
        try:
            r = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT)
        except KeyboardInterrupt:
            subprocess.run(["docker", "stop", "-t", "0", container], capture_output=True)
            raise
        if r.returncode:
            raise PkgError(f"{name}: the build failed (rc {r.returncode})")
        missing = [o for o in build["outputs"] if outputs and not os.path.isfile(os.path.join(out, o))]
        if missing:
            raise PkgError(f"{name}: the build wrote no {', '.join(missing)}")
        doc["sdk_image_id"] = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                                             capture_output=True, text=True).stdout.strip()
        return doc
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _files_of(folder: str) -> dict:
    out = {}
    for dp, _dn, fn in os.walk(folder):
        for n in fn:
            p = os.path.join(dp, n)
            rel = os.path.relpath(p, folder)
            if rel not in ("build.json", "build.log"):
                out[rel] = {"sha256": sha256_file(p), "bytes": os.path.getsize(p)}
    return dict(sorted(out.items()))


def entry_dir(name: str, root: str = ROOT) -> str:
    return os.path.join(build_dir(), key(name, root))


def ensure(name: str, root: str = ROOT) -> str:
    """The package's cache entry (its folder), built first when the cache lacks it. Builds of one key never run
    twice at once (a lock file per key)."""
    k = key(name, root)
    final = os.path.join(build_dir(), k)
    if os.path.isfile(os.path.join(final, "build.json")):
        return final
    os.makedirs(build_dir(), exist_ok=True)
    with open(os.path.join(build_dir(), f".{k}.lock"), "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        if os.path.isfile(os.path.join(final, "build.json")):
            return final
        tmp = tempfile.mkdtemp(prefix=f".{name.replace(':', '-')}-", dir=build_dir())
        try:
            out = os.path.join(tmp, "out")
            with open(os.path.join(tmp, "build.log"), "w") as log:
                doc = run_build(name, out, root, log=log)
            shutil.move(os.path.join(tmp, "build.log"), os.path.join(out, "build.log"))
            if key_of({k2: v for k2, v in doc.items() if k2 != "sdk_image_id"}) != k:
                raise PkgError(f"{name}: an input changed during the build")
            record = {"package": name, "key": k, "made_from": doc, "files": _files_of(out)}
            with open(os.path.join(out, "build.json"), "w") as fh:
                json.dump(record, fh, indent=1, sort_keys=True)
                fh.write("\n")
            for dp, _dn, fn in os.walk(out):
                for n in fn:
                    p = os.path.join(dp, n)
                    os.chmod(p, 0o555 if os.access(p, os.X_OK) else 0o444)
            os.replace(out, final)
        except BaseException:
            log_path = os.path.join(tmp, "out", "build.log") if os.path.exists(os.path.join(tmp, "out", "build.log")) \
                else os.path.join(tmp, "build.log")
            if os.path.exists(log_path):
                with open(log_path, errors="replace") as fh:
                    tail = fh.read()[-4000:]
                print(f"== {name}: the end of the build log\n{tail}", file=sys.stderr)
            raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return final


def path(name: str, output: str, root: str = ROOT) -> str:
    """The file of one output in the build cache, the package built first when missing."""
    if output not in load(name, root)["build"]["outputs"]:
        raise PkgError(f"{name} has no output {output}")
    return os.path.join(ensure(name, root), output)


def again(name: str, root: str = ROOT) -> tuple:
    """Builds the package once more into a scratch folder and compares it with the cache's entry (made first when
    missing). Returns (the outputs that differ, the build's other files that differ: logs and records, such as a
    make log's order or a time, never compared for reproducibility)."""
    entry = ensure(name, root)
    outputs = set(load(name, root)["build"]["outputs"])
    tmp = tempfile.mkdtemp(prefix=f"pp-pkg-again-{name.replace(':', '-')}-")
    try:
        out = os.path.join(tmp, "out")
        with open(os.path.join(tmp, "build.log"), "w") as log:
            run_build(name, out, root, log=log)
        a, b = _files_of(entry), _files_of(out)
        diff = [rel for rel in sorted(set(a) | set(b)) if a.get(rel) != b.get(rel)]
        return [rel for rel in diff if rel in outputs], [rel for rel in diff if rel not in outputs]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def source_file(name: str, file: str, root: str = ROOT) -> str:
    """A file of a package that is only files (no build: packages/linux-firmware), named by its path in the upstream
    tree: the download cache's entry (tools/fetch.py; the network only for an entry the cache lacks, never with
    PP_OFFLINE=1). The entry is read only; callers read it."""
    path = recipe_path(name, root)
    if not os.path.isfile(path):
        raise PkgError(f"no package {name} (packages/{name}/package.json)")
    with open(path) as fh:
        recipe = json.load(fh)
    for f in recipe.get("files") or []:
        if f.get("path") == file:
            urls = [u for u in (f.get("url"), f.get("mirror_url")) if isinstance(u, str)]
            try:
                return fetch.ensure(urls, f["sha256"], f.get("bytes"))
            except fetch.FetchError as exc:
                raise PkgError(f"{name} {file}: {exc}") from None
    raise PkgError(f"packages/{name}/package.json has no file {file}")


def packages(root: str = ROOT) -> list:
    """Every target with a build: a package's name, or NAME:CHIP for each chip of one built per chip."""
    folder = os.path.join(root, "packages")
    out = []
    for n in sorted(os.listdir(folder)):
        p = os.path.join(folder, n, "package.json")
        if os.path.isfile(p):
            with open(p) as fh:
                recipe = json.load(fh)
            if isinstance(recipe.get("build"), dict):
                out += [f"{n}:{c}" for c in chips_of(recipe)] or [n]
    return out


# --------------------------------------------------------------- commands ---

def verdict(name: str, bad: list) -> str:
    if bad:
        return "NOT as pinned"
    return "as pinned" if locks(name) else "built (no pin names its outputs)"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("path")
    p.add_argument("package")
    p.add_argument("output")
    b = sub.add_parser("build")
    b.add_argument("packages", nargs="+")
    b.add_argument("--again", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("package")
    r.add_argument("--out", required=True)
    r.add_argument("--env", action="append", default=[])
    k = sub.add_parser("key")
    k.add_argument("package")
    k.add_argument("--json", action="store_true")
    c = sub.add_parser("check")
    c.add_argument("packages", nargs="*")
    sub.add_parser("list")
    f = sub.add_parser("file")
    f.add_argument("package")
    f.add_argument("path")
    t = sub.add_parser("listing")
    t.add_argument("dir")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "listing":
            if not os.path.isdir(args.dir):
                raise PkgError(f"{args.dir}: not a folder")
            print(tree_listing(args.dir))
            return 0
        if args.cmd == "file":
            print(source_file(args.package, args.path))
            return 0
        if args.cmd == "path":
            print(path(args.package, args.output))
            return 0
        if args.cmd == "key":
            doc = key_doc(args.package)
            print(json.dumps(doc, indent=1, sort_keys=True) if args.json else key_of(doc))
            return 0
        if args.cmd == "run":
            env = dict(e.split("=", 1) for e in args.env)
            run_build(args.package, os.path.abspath(args.out), env=env, outputs=False)
            print(os.path.abspath(args.out))
            return 0
        if args.cmd == "build":
            status = 0
            for name in args.packages:
                entry = ensure(name)
                bad = check_locks(name, entry)
                for line in bad:
                    print(f"differs: {line}")
                if args.again:
                    diff, records = again(name)
                    print(f"{name}: built again: outputs " + ("identical" if not diff else "DIFFER: " + ", ".join(diff))
                          + (f" (records that differ, not outputs: {', '.join(records)})" if records else ""))
                    status |= 1 if diff else 0
                print(f"{name} {os.path.basename(entry)} " + verdict(name, bad))
                status |= 1 if bad else 0
            return status
        if args.cmd == "check":
            # The locks themselves first (tools/locks.py check): a lost lock or entry is a failure, never a skip.
            lock_problems = lockfiles.check(ROOT)
            for line in lock_problems:
                print(f"locks: {line}")
            status = 1 if lock_problems else 0
            for name in args.packages or packages():
                entry = entry_dir(name)
                if not os.path.isfile(os.path.join(entry, "build.json")):
                    print(f"{name} {os.path.basename(entry)} not in the build cache")
                    status = 1
                    continue
                bad = check_locks(name, entry)
                for line in bad:
                    print(f"differs: {line}")
                print(f"{name} {os.path.basename(entry)} " + verdict(name, bad))
                status |= 1 if bad else 0
            return status
        if args.cmd == "list":
            for name in packages():
                entry = entry_dir(name)
                print(f"{name} {os.path.basename(entry)} "
                      f"{'cached' if os.path.isfile(os.path.join(entry, 'build.json')) else 'missing'}")
            return 0
    except (PkgError, sdk.SdkError, fetch.FetchError, OSError, ValueError, KeyError) as exc:
        print(f"pkg: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
