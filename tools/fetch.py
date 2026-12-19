#!/usr/bin/env python3
"""The download cache: every upstream file a build reads, one file per SHA-256. Run with python3 -I.

  python3 -I tools/fetch.py get --sha256 HASH --url URL [--url MIRROR]... --out FILE [--size BYTES]
  python3 -I tools/fetch.py fill MANIFEST --out DIR     every entry pinned in MANIFEST, by its file name
  python3 -I tools/fetch.py seed DIR...                 hash copies already on disk into the cache (no network)
  python3 -I tools/fetch.py check [--json]              every pinned entry and whether the cache holds it
  python3 -I tools/fetch.py list [--json]               every pinned entry (name, version, file, url, size, ...)
  python3 -I tools/fetch.py get --tree TREE [--sha256 HASH] --url URL --out FILE    a source archive pinned by its files
  python3 -I tools/fetch.py tree ARCHIVE [--strip N]    the git tree hash of an archive's files

The cache is $PP_DL (default ~/.cache/paperplane): PP_DL/sha256/<hash>, read-only files. `get` and `fill` leave FILE
holding the pinned bytes as a clone of the cache's file (so a copy costs no space), downloading only when neither
holds them; PP_OFFLINE=1 forbids downloads. A FILE with other bytes is refused. `get` without --sha256 (the pin modes
of fetch_debian_set.sh) caches a download under the hash it has. `get --tree` pins an archive by the git tree of its
files, which is the same for any archiver.

The entries are every pinned upstream file in chips/, manifest/ and packages/, and the menu's third_party/pins.json
when its checkout is found. Downloaded files are untrusted: they are only hashed and copied (an archive's members are
read as data, never extracted or run).
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HEX64 = re.compile(r"[0-9a-f]{64}")
SNAPSHOT_BASE = "https://snapshot.debian.org/archive"
DEBIAN_MIRROR = "https://deb.debian.org/debian"
SECURITY_MIRROR = "https://security.debian.org/debian-security"
SNAPSHOT_POOL = re.compile(r"(https?://snapshot\.debian\.org/archive)/(debian|debian-security)/(\d{8}T\d{6}Z)/(pool/.+)")
CHUNK = 1 << 20


class FetchError(Exception):
    pass


# ------------------------------------------------------------------ the cache ---

def cache_dir() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("PP_DL") or "~/.cache/paperplane"))


def offline() -> bool:
    return os.environ.get("PP_OFFLINE", "") not in ("", "0")


def entry_path(sha256: str) -> str:
    return os.path.join(cache_dir(), "sha256", sha256)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def clone(src: str, dst: str) -> None:
    """dst becomes a copy of src: an APFS clone (cp -c) or a reflink where the file system has them."""
    flag = "-c" if sys.platform == "darwin" else "--reflink=auto"
    if subprocess.run(["cp", flag, src, dst], capture_output=True).returncode != 0:
        shutil.copyfile(src, dst)


def _tmp_in(folder: str, name: str) -> str:
    os.makedirs(folder, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix=f".{name[:40]}.", suffix=".part", dir=folder)
    os.close(fd)
    os.unlink(path)
    return path


def has(sha256: str) -> bool:
    """The cache holds the entry, with the right bytes (a damaged entry is removed, so it is fetched again)."""
    path = entry_path(sha256)
    if not os.path.isfile(path):
        return False
    if sha256_file(path) == sha256:
        return True
    os.chmod(path, 0o644)
    os.unlink(path)
    return False


def store(src: str, sha256: str = None) -> str:
    """Puts a copy of src into the cache under its hash (checked against sha256 when given); returns the hash."""
    folder = os.path.join(cache_dir(), "sha256")
    tmp = _tmp_in(folder, os.path.basename(src))
    clone(src, tmp)
    found = sha256_file(tmp)
    if sha256 and found != sha256:
        os.unlink(tmp)
        raise FetchError(f"{src}: SHA-256 {found}, not the pinned {sha256}")
    os.chmod(tmp, 0o444)
    os.replace(tmp, entry_path(found))
    return found


def with_mirrors(urls):
    """A snapshot pool file is tried first at Debian's mirror (snapshot.debian.org can be slow; a pool file there
    is the same file while the mirror keeps that version, and the hash decides), then at the snapshot, then in the
    snapshot's debian-archive."""
    out = []
    for url in urls:
        m = SNAPSHOT_POOL.fullmatch(url)
        if m:
            snap, archive, date, pool = m.groups()
            out.append(f"{DEBIAN_MIRROR if archive == 'debian' else SECURITY_MIRROR}/{pool}")
        out.append(url)
        if m:
            # Once Debian archives a release, its pool files leave the snapshot's own archive at later dates.
            out.append(f"{snap}/debian-archive/{date}/{archive}/{pool}")
    return list(dict.fromkeys(out))


def download(urls, sha256: str = None, size: int = None) -> str:
    """Fetches the first URL that gives the pinned bytes into the cache; returns the hash."""
    if offline():
        raise FetchError(f"not in the download cache ({cache_dir()}) and PP_OFFLINE is set: "
                         f"{sha256 or 'no pin'} from {urls[0]}" + (f" ({size} bytes)" if size else ""))
    urls = with_mirrors(urls) if sha256 else list(urls)
    folder = os.path.join(cache_dir(), "sha256")
    errors = []
    for url in urls:
        tmp = _tmp_in(folder, os.path.basename(urllib.parse.urlparse(url).path) or "download")
        print(f"== fetching {url}", file=sys.stderr, flush=True)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "paperplane-fetch/1"})
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as out:
                shutil.copyfileobj(resp, out, CHUNK)
        except OSError as exc:
            errors.append(f"{url}: {exc}")
            if os.path.exists(tmp):
                os.unlink(tmp)
            continue
        found = sha256_file(tmp)
        if sha256 and found != sha256:
            errors.append(f"{url}: SHA-256 {found}, not the pinned {sha256}")
            os.unlink(tmp)
            continue
        os.chmod(tmp, 0o444)
        os.replace(tmp, entry_path(found))
        return found
    raise FetchError("; ".join(errors) or "no URL")


def ensure(urls, sha256: str, size: int = None, have: str = None) -> str:
    """The cache's path of the entry: from the cache, from `have` (a file with those bytes), else downloaded."""
    if has(sha256):
        return entry_path(sha256)
    if have and os.path.isfile(have) and sha256_file(have) == sha256:
        store(have, sha256)
        return entry_path(sha256)
    download(urls, sha256, size)
    return entry_path(sha256)


def get(out: str, urls, sha256: str = None, size: int = None) -> str:
    """out holds the pinned bytes when this returns (see the module's text). Returns out."""
    out = os.path.abspath(out)
    if sha256 is None:
        if os.path.isfile(out):
            store(out)
            return out
        found = download(urls)
        src = entry_path(found)
    else:
        if not HEX64.fullmatch(sha256):
            raise FetchError(f"not a SHA-256: {sha256!r}")
        if os.path.lexists(out):
            if not os.path.isfile(out) or sha256_file(out) != sha256:
                raise FetchError(f"{out} is not the pinned file ({sha256})")
            if not has(sha256):
                store(out, sha256)
            return out
        src = ensure(urls, sha256, size)
    folder = os.path.dirname(out)
    tmp = _tmp_in(folder, os.path.basename(out))
    clone(src, tmp)
    os.chmod(tmp, 0o644)
    if sha256 and sha256_file(tmp) != sha256:
        os.unlink(tmp)
        raise FetchError(f"{out}: the copy from the cache is not the pinned file")
    os.replace(tmp, out)
    return out


# ------------------------------------------------------- source archives ---

def _tree_object(node: dict) -> bytes:
    """A git tree object's SHA-1 for {name: (mode, sha1) or {...}}, entries in git's order (a tree sorts as name/)."""
    items = []
    for name, v in node.items():
        raw = name.encode("utf-8", "surrogateescape")
        if isinstance(v, dict):
            items.append((raw + b"/", b"40000", raw, _tree_object(v)))
        else:
            items.append((raw, v[0], raw, v[1]))
    body = b"".join(mode + b" " + raw + b"\0" + sha for _key, mode, raw, sha in sorted(items))
    return hashlib.sha1(b"tree %d\0" % len(body) + body).digest()


def git_tree_of_tar(path: str, strip: int = 1) -> str:
    """The git tree hash of an archive's files and links, its first `strip` path parts dropped: what `git
    rev-parse COMMIT^{tree}` says of the commit the archive was made from (git keeps no folders, no owners, no
    times, and of the mode only whether the file's owner may run it). Members are read, never extracted."""
    root = {}
    with tarfile.open(path) as tf:
        for m in tf:
            parts = [p for p in m.name.split("/") if p not in ("", ".")][strip:]
            if not parts or m.isdir():
                continue
            if ".." in parts:
                raise FetchError(f"{path}: {m.name}: a path out of the archive")
            if m.issym():
                mode, data = b"120000", m.linkname.encode("utf-8", "surrogateescape")
            elif m.isfile():
                mode, data = (b"100755" if m.mode & 0o100 else b"100644"), tf.extractfile(m).read()
            else:
                raise FetchError(f"{path}: {m.name}: neither a file nor a symbolic link")
            node = root
            for p in parts[:-1]:
                node = node.setdefault(p, {})
                if not isinstance(node, dict):
                    raise FetchError(f"{path}: {m.name}: a file where a folder should be")
            node[parts[-1]] = (mode, hashlib.sha1(b"blob %d\0" % len(data) + data).digest())
    if not root:
        raise FetchError(f"{path}: no files")
    return _tree_object(root).hex()


def tar_files(path: str, rels, strip: int = 1) -> dict:
    """{rel: bytes} of the archive's files at the paths rels (its first `strip` path parts dropped), read in one
    pass, never extracted. A path the archive lacks is left out."""
    want, out = set(rels), {}
    with tarfile.open(path) as tf:
        for m in tf:
            rel = "/".join([p for p in m.name.split("/") if p not in ("", ".")][strip:])
            if rel in want and m.isfile():
                out[rel] = tf.extractfile(m).read()
                if len(out) == len(want):
                    break
    return out


def get_tree(out: str, urls, tree: str, sha256: str = None, strip: int = 1) -> str:
    """out holds an archive whose files are the git tree `tree` when this returns (see the module's text)."""
    out = os.path.abspath(out)
    if not re.fullmatch(r"[0-9a-f]{40}", tree or ""):
        raise FetchError(f"not a git tree hash: {tree!r}")
    if sha256 and (has(sha256) or (os.path.isfile(out) and sha256_file(out) == sha256)):
        get(out, urls, sha256)
    elif os.path.lexists(out):
        if not os.path.isfile(out):
            raise FetchError(f"{out} is not a file")
    else:
        found = download(urls)
        src = entry_path(found)
        got = git_tree_of_tar(src, strip)
        if got != tree:
            os.chmod(src, 0o644)
            os.unlink(src)
            raise FetchError(f"{urls[0]}: its files are git tree {got}, not the pinned {tree}")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = _tmp_in(os.path.dirname(out), os.path.basename(out))
        clone(src, tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, out)
    got = git_tree_of_tar(out, strip)
    if got != tree:
        raise FetchError(f"{out}: its files are git tree {got}, not the pinned {tree}")
    if not has(sha256_file(out)):
        store(out)
    return out


# ------------------------------------------------------------- the entries ---

def _file_of(d: dict, url: str) -> str:
    for key in ("file", "archive"):
        v = d.get(key)
        if isinstance(v, str) and "." in v and "/" not in v:
            return v
    return urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(url).path))


def _site_of(url: str) -> str:
    return url.rsplit("/", 1)[0]


def _entry(sha256, urls, file, where, size=None, name=None, version=None, license=None, local=None):
    urls = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))]
    return {"name": name or file, "version": version, "file": file, "site": _site_of(urls[0]) if urls else None,
            "urls": urls, "sha256": sha256, "size": size if isinstance(size, int) else None,
            "license": license if isinstance(license, str) else None, "local": local, "pinned_in": [where]}


def _walk(node, path, rel, out, snapshot=None):
    if isinstance(node, dict):
        snapshot = node.get("snapshot") if isinstance(node.get("snapshot"), str) else snapshot
        url = node.get("url") if isinstance(node.get("url"), str) else node.get("upstream")
        sha = next((node[k] for k in ("sha256", "deb_sha256") if isinstance(node.get(k), str)
                    and HEX64.fullmatch(node[k])), None)
        where = f"{rel}:{'.'.join(map(str, path)) or '.'}"
        if sha and isinstance(url, str) and url.startswith("http"):
            out.append(_entry(sha, [url, node.get("mirror_url")], _file_of(node, url), where,
                              size=node.get("size", node.get("bytes")), name=node.get("name"),
                              version=node.get("version"), license=node.get("licence", node.get("license")),
                              local=node.get("local")))
        inr, inr_sha = node.get("inrelease_url"), node.get("inrelease_sha256")
        if isinstance(inr, str) and isinstance(inr_sha, str) and HEX64.fullmatch(inr_sha):
            suite = inr.rstrip("/").split("/")[-2]
            out.append(_entry(inr_sha, [inr], "InRelease", where, name=f"{suite} InRelease"))
            pxz = node.get("packages_xz")
            if isinstance(pxz, dict) and HEX64.fullmatch(str(pxz.get("sha256", ""))):
                u = _site_of(inr) + "/main/binary-arm64/Packages.xz"
                out.append(_entry(pxz["sha256"], [u], "Packages.xz", where + ".packages_xz", size=pxz.get("size"),
                                  name=f"{suite} main arm64 Packages.xz"))
        # A .deb set (sdk/<sdk>/*.json): archive + pool at the record's snapshot.
        if isinstance(node.get("pool"), str) and isinstance(node.get("archive"), str) and sha and snapshot:
            pool = node["pool"]
            urls = [f"{SNAPSHOT_BASE}/{node['archive']}/{snapshot}/{pool}"]
            out.append(_entry(sha, urls, node.get("file") or urllib.parse.unquote(os.path.basename(pool)), where,
                              size=node.get("size"), name=node.get("package"), version=node.get("version")))
        for k, v in node.items():
            _walk(v, path + [k], rel, out, snapshot)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _walk(v, path + [i], rel, out, snapshot)


def _debian_sources(doc, rel, out):
    """manifest/portlibs-build.json: Debian source packages (directory + files) and their indexes."""
    date = None
    m = re.search(r"\d{8}T\d{6}Z", json.dumps(doc.get("container", {})))
    if m:
        date = m.group()
    if not date:
        return
    indexes = doc.get("indexes") or {}
    for suite, rec in indexes.items():
        base = f"{SNAPSHOT_BASE}/{rec.get('archive', 'debian')}/{date}/dists/{suite}"
        if HEX64.fullmatch(str(rec.get("inrelease_sha256", ""))):
            out.append(_entry(rec["inrelease_sha256"], [base + "/InRelease"], "InRelease",
                              f"{rel}:indexes.{suite}", name=f"{suite} InRelease"))
        if HEX64.fullmatch(str(rec.get("sources_xz_sha256", ""))):
            out.append(_entry(rec["sources_xz_sha256"], [base + "/main/source/Sources.xz"], "Sources.xz",
                              f"{rel}:indexes.{suite}", name=f"{suite} main Sources.xz"))
    for i, src in enumerate(doc.get("sources") or []):
        suite = src.get("suite", "")
        archive = (indexes.get(suite) or {}).get("archive") or ("debian-security" if suite.endswith("-security")
                                                               else "debian")
        for j, f in enumerate(src.get("files") or []):
            if HEX64.fullmatch(str(f.get("sha256", ""))):
                u = f"{SNAPSHOT_BASE}/{archive}/{date}/{src['directory']}/{urllib.parse.quote(f['file'])}"
                out.append(_entry(f["sha256"], [u], f["file"], f"{rel}:sources.{i}.files.{j}", size=f.get("size"),
                                  name=src.get("name"), version=src.get("version")))


def menu_checkout():
    path = os.environ.get("PAPERPLANE_MENU") or os.path.join(ROOT, "..", "paperplane-menu")
    return os.path.abspath(path) if os.path.isfile(os.path.join(path, "third_party", "pins.json")) else None


# The folders pins are read from: chips/ and packages/ beside manifest/, and sdk/ (the build environments' package
# sets).
PIN_DIRS = ("chips", "manifest", "packages", "sdk")


def pin_files():
    """(repository root, relative path) of every file pins are read from."""
    files = []
    for top in PIN_DIRS:
        for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, top)):
            dirnames.sort()
            for n in sorted(filenames):
                if n.endswith(".json"):
                    files.append((ROOT, os.path.relpath(os.path.join(dirpath, n), ROOT)))
    menu = menu_checkout()
    if menu:
        files.append((menu, "third_party/pins.json"))
    return files


def entries_of(root: str, rel: str):
    with open(os.path.join(root, rel)) as fh:
        doc = json.load(fh)
    label = rel if root == ROOT else f"paperplane-menu/{rel}"
    out = []
    _walk(doc, [], label, out)
    if isinstance(doc, dict) and "indexes" in doc and "sources" in doc:
        _debian_sources(doc, label, out)
    return out


def catalogue():
    """Every pinned entry, one per SHA-256 (the places it is pinned in merged)."""
    by_sha = {}
    for root, rel in pin_files():
        for e in entries_of(root, rel):
            have = by_sha.get(e["sha256"])
            if have is None:
                by_sha[e["sha256"]] = e
                continue
            have["pinned_in"] += e["pinned_in"]
            have["urls"] += [u for u in e["urls"] if u not in have["urls"]]
            for k in ("size", "version", "license", "local"):
                have[k] = have[k] or e[k]
    return sorted(by_sha.values(), key=lambda e: (e["file"], e["sha256"]))


# ------------------------------------------------------------------ seeding ---

def _skip_dir(path: str, name: str) -> bool:
    # Never look inside a Wi-Fi folder found on the way (they hold networks and keys), nor git's store.
    return "wifi" in name.lower() or name in (".git", "node_modules") or os.path.abspath(path) == cache_dir()


def seed(dirs, entries=None, log=print, include_wifi=False):
    """Copies every missing entry found under dirs (by file name, then by size) into the cache. No network.
    Folders with "wifi" in their path are left unread, unless include_wifi and the folder is named itself."""
    entries = catalogue() if entries is None else entries
    missing = [e for e in entries if not has(e["sha256"])]
    names, sizes = {}, {}
    for e in missing:
        for n in {e["file"], os.path.basename(e["local"] or "")} - {""}:
            names.setdefault(n, []).append(e)
        if e["size"]:
            sizes.setdefault(e["size"], []).append(e)
    found_names, found_sizes = {}, {}
    for top in dirs:
        top = os.path.abspath(top)
        if "wifi" in top.lower() and not include_wifi:
            log(f"skipped {top} (a Wi-Fi folder: name it with --include-wifi to read its file names)")
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [d for d in dirnames if not _skip_dir(os.path.join(dirpath, d), d)]
            for n in filenames:
                # The name, or a builder's local name ending in it after a '-' (main-source-Sources.xz,
                # gitlab-mesa-mesa-26.2.4.tar.gz).
                hit = n if n in names else next((n[i + 1:] for i in range(len(n)) if n[i] == "-"
                                                 and n[i + 1:] in names), None)
                if hit:
                    found_names.setdefault(hit, []).append(os.path.join(dirpath, n))
                elif sizes:
                    p = os.path.join(dirpath, n)
                    try:
                        st = os.lstat(p)
                    except OSError:
                        continue
                    if st.st_size in sizes and os.path.isfile(p) and not os.path.islink(p):
                        found_sizes.setdefault(st.st_size, []).append(p)
    hashed, seeded = {}, 0
    for e in missing:
        cands = []
        for n in (e["file"], os.path.basename(e["local"] or "")):
            cands += found_names.get(n, [])
        cands += found_sizes.get(e["size"], []) if e["size"] else []
        for p in dict.fromkeys(cands):
            try:
                if e["size"] and os.path.getsize(p) != e["size"]:
                    continue
                h = hashed.get(p) or hashed.setdefault(p, sha256_file(p))
            except OSError:
                continue
            if h == e["sha256"]:
                store(p, e["sha256"])
                seeded += 1
                log(f"seeded {e['file']} {e['sha256'][:12]} from {p}")
                break
    return seeded


# ------------------------------------------------------------------ commands ---

def cmd_check(args):
    entries = catalogue()
    missing = [e for e in entries if not has(e["sha256"])]
    if args.json:
        json.dump({"cache": cache_dir(), "entries": len(entries), "missing": missing}, sys.stdout, indent=1)
        print()
    else:
        for e in missing:
            size = f"{e['size']} bytes" if e["size"] else "size not pinned"
            print(f"missing {e['file']} {e['sha256'][:12]} {size} {e['urls'][0] if e['urls'] else '(no URL)'}"
                  f"  [{e['pinned_in'][0]}]")
        print(f"{len(entries) - len(missing)} of {len(entries)} entries in {cache_dir()}")
    return 1 if missing else 0


def cmd_list(args):
    entries = catalogue()
    if args.json:
        json.dump(entries, sys.stdout, indent=1)
        print()
    else:
        for e in entries:
            print(f"{e['sha256'][:12]} {e['file']} {e['size'] or '-'} {e['urls'][0] if e['urls'] else '-'}")
    return 0


def cmd_fill(args):
    rel = os.path.relpath(os.path.abspath(args.manifest), ROOT)
    entries = entries_of(ROOT, rel) if not rel.startswith("..") else entries_of(os.path.dirname(
        os.path.abspath(args.manifest)), os.path.basename(args.manifest))
    if args.only_suffix:
        entries = [e for e in entries if e["file"].endswith(args.only_suffix)]
    seen = {}
    for e in entries:
        if seen.setdefault(e["file"], e["sha256"]) != e["sha256"]:
            raise FetchError(f"{args.manifest}: two pins for {e['file']}")
    os.makedirs(args.out, exist_ok=True)
    for e in entries:
        get(os.path.join(args.out, e["file"]), e["urls"], e["sha256"], e["size"])
    print(f"{len(seen)} files in {args.out}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get")
    g.add_argument("--sha256")
    g.add_argument("--url", action="append", required=True)
    g.add_argument("--out", required=True)
    g.add_argument("--size", type=int)
    g.add_argument("--tree", help="a source archive: the git tree hash of its files (the pin)")
    g.add_argument("--strip", type=int, default=1, help="with --tree: leading path parts to drop (default 1)")
    t = sub.add_parser("tree")
    t.add_argument("archive")
    t.add_argument("--strip", type=int, default=1)
    f = sub.add_parser("fill")
    f.add_argument("manifest")
    f.add_argument("--out", required=True)
    f.add_argument("--only-suffix", help="only the entries whose file name ends so (such as .deb)")
    s = sub.add_parser("seed")
    s.add_argument("dirs", nargs="+")
    s.add_argument("--include-wifi", action="store_true", help="read file names in a named folder with wifi in "
                   "its path (folders named wifi found on the way are still skipped)")
    for name in ("check", "list"):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "get":
            if args.tree:
                get_tree(args.out, args.url, args.tree, args.sha256, args.strip)
            else:
                get(args.out, args.url, args.sha256, args.size)
            return 0
        if args.cmd == "tree":
            print(git_tree_of_tar(args.archive, args.strip))
            return 0
        if args.cmd == "fill":
            return cmd_fill(args)
        if args.cmd == "seed":
            n = seed(args.dirs, include_wifi=args.include_wifi)
            print(f"seeded {n}; ", end="")
            return cmd_check(argparse.Namespace(json=False))
        return cmd_check(args) if args.cmd == "check" else cmd_list(args)
    except FetchError as exc:
        print(f"fetch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
