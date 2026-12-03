#!/usr/bin/env python3
"""The build SDKs (sdk/<sdk>/): Docker images made offline from pinned files in the download cache. Run with python3 -I.

  python3 -I tools/sdk.py tag SDK [SET]      the image's name (from the files only; nothing is built)
  python3 -I tools/sdk.py image SDK [SET]    the image's name; the image is built first when it is missing
  python3 -I tools/sdk.py list               every SDK and set: name, whether the image is here, its id
  python3 -I tools/sdk.py get SDK KEY        a value of sdk/<sdk>/sdk.json (base_image, snapshot, platform)

An SDK is sdk/<sdk>/: sdk.json (base image by digest, platform, kind, sets), a two-stage Dockerfile (sdk: the base
image with base.json; set: one of sets/<set>.json on it) and those package lists, each file pinned by SHA-256.

The stage's files come from the download cache (tools/fetch.py fill) and go to `docker build --network none` as named
contexts; the Dockerfile checks them again and installs exactly them. The image is named pp-sdk-<sdk>[-<set>]:<12 hex>,
the hash of what it is made from, so a new input is a new name and an old image is never changed. Nothing is pruned.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SDK_DIR = os.path.join(ROOT, "sdk")


class SdkError(Exception):
    pass


def load(sdk):
    folder = os.path.join(SDK_DIR, sdk)
    path = os.path.join(folder, "sdk.json")
    if not os.path.isfile(path):
        raise SdkError(f"no SDK {sdk} (sdk/{sdk}/sdk.json)")
    with open(path) as fh:
        spec = json.load(fh)
    return folder, spec


def set_path(folder, name):
    return os.path.join(folder, "base.json") if name is None else os.path.join(folder, "sets", name + ".json")


def files_of(path):
    """(file, sha256) of a set's package files, sorted by file name."""
    with open(path) as fh:
        doc = json.load(fh)
    rows = doc.get("debs") or doc.get("apks") or []
    out = []
    for r in rows:
        if not r.get("sha256"):
            raise SdkError(f"{os.path.relpath(path, ROOT)}: {r.get('file')} has no sha256 (not pinned yet)")
        out.append((r["file"], r["sha256"]))
    return sorted(out)


def pins_text(files):
    return "".join(f"{sha}  {name}\n" for name, sha in files)


def tag(sdk, name=None):
    folder, spec = load(sdk)
    if name is not None and name not in spec.get("sets", []):
        raise SdkError(f"sdk/{sdk}: no set {name} (sdk.json sets: {', '.join(spec.get('sets', []))})")
    h = hashlib.sha256()
    for part in ("Dockerfile", "sdk.json"):
        with open(os.path.join(folder, part), "rb") as fh:
            h.update(part.encode() + b"\0" + fh.read() + b"\0")
    h.update(b"base\0" + pins_text(files_of(set_path(folder, None))).encode())
    if name is not None:
        h.update(b"set\0" + name.encode() + b"\0" + pins_text(files_of(set_path(folder, name))).encode())
    return f"pp-sdk-{sdk}" + (f"-{name}" if name else "") + ":" + h.hexdigest()[:12]


def exists(image):
    return subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0


def fill(set_file, out):
    """The set's files into out/ from the download cache, and their SHA-256 list into out-pins/."""
    r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "fetch.py"), "fill", set_file, "--out", out],
                       stdout=subprocess.PIPE, stderr=sys.stderr, text=True)
    if r.returncode:
        raise SdkError(f"{os.path.relpath(set_file, ROOT)}: the files are not all in the download cache")
    files = files_of(set_file)
    have = sorted(os.listdir(out))
    if have != [n for n, _ in files]:
        raise SdkError(f"{out}: not exactly the files of {set_file}")
    return files


def build(sdk, name=None):
    image = tag(sdk, name)
    if exists(image):
        return image
    folder, spec = load(sdk)
    unit = "apks" if spec["kind"] == "alpine" else "debs"
    print(f"== making {image}", file=sys.stderr, flush=True)
    tmp = tempfile.mkdtemp(prefix="pp-sdk-")
    try:
        args = ["docker", "build", "--platform", spec["platform"], "--network", "none", "--progress", "plain"]
        stages = [("sdk", None)] + ([("set", name)] if name else [])
        for stage, s in stages:
            files_dir, pins_dir = os.path.join(tmp, stage, unit), os.path.join(tmp, stage, "pins")
            os.makedirs(pins_dir)
            files = fill(set_path(folder, s), files_dir)
            with open(os.path.join(pins_dir, unit + ".sha256"), "w") as fh:
                fh.write(pins_text(files))
            args += ["--build-context", f"{stage}-{unit}={files_dir}", "--build-context", f"{stage}-pins={pins_dir}"]
        for key, pin in sorted((spec.get("files") or {}).items()):
            d = os.path.join(tmp, "files", key)
            os.makedirs(d)
            r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "fetch.py"), "get", "--url", pin["url"],
                                "--sha256", pin["sha256"], "--out", os.path.join(d, pin["file"])], stderr=sys.stderr)
            if r.returncode:
                raise SdkError(f"sdk/{sdk}: {pin['file']} is not in the download cache")
            with open(os.path.join(d, key + ".sha256"), "w") as fh:
                fh.write(f"{pin['sha256']}  {pin['file']}\n")
            args += ["--build-context", f"{key}={d}"]
        if not name:
            args += ["--target", "sdk"]
        args += ["-t", image, "-f", os.path.join(folder, "Dockerfile"), folder]
        r = subprocess.run(args, stdout=sys.stderr, stderr=sys.stderr)
        if r.returncode:
            raise SdkError(f"docker build of {image} failed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return image


def main(argv):
    try:
        if len(argv) in (2, 3) and argv[0] in ("tag", "image"):
            print((tag if argv[0] == "tag" else build)(argv[1], argv[2] if len(argv) == 3 else None))
            return 0
        if len(argv) == 3 and argv[0] == "get":
            print(load(argv[1])[1][argv[2]])
            return 0
        if argv == ["list"]:
            for sdk in sorted(os.listdir(SDK_DIR)):
                if not os.path.isfile(os.path.join(SDK_DIR, sdk, "sdk.json")):
                    continue
                for name in [None] + load(sdk)[1].get("sets", []):
                    image = tag(sdk, name)
                    r = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                                       capture_output=True, text=True)
                    print(f"{image} {r.stdout.strip() if r.returncode == 0 else 'missing'}")
            return 0
    except (SdkError, OSError, ValueError, KeyError) as exc:
        print(f"sdk: {exc}", file=sys.stderr)
        return 1
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
