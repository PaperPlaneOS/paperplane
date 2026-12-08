"""The image's release facts: its version, the system's /etc/paperplane-release, the card's BOOT/card.txt and the
update keys the system trusts (/etc/paperplane-update-keys). ppupdate (packages/ppupdate) reads all three; the update
file tool (tools/make_update.py) reads the release file from the image's system.

Version: manifest/release.json {"format": 1, "version": "YYYY.MM.N"} (N 1-999) for a plain image; a test image
(built with a test kit) takes the development version 0000.00.N, N from the builder's dev_version (default 1). The
sequence, the number ppupdate compares, is YYYY*100000 + MM*1000 + N, so every release sorts above every development
build. A plain image with a development version and a test image with a release version are refused.

Keys: manifest/update-keys.json {"format": 1, "keys": [{"name", "role": "release"|"development", "public": hex}]}.
A plain image trusts the release keys only; a test image the release and the development keys. After staging, the
keys file is read back and a plain image holding any development key is refused.

Both manifests are read from this repository (never a family's REPO_ROOT, which tests point at a copy of the
family's inputs), as manifest/test-words.json is. Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import json
import os
import re

from image import common

BuildError = common.BuildError

RELEASE_JSON = os.path.join("manifest", "release.json")
UPDATE_KEYS_JSON = os.path.join("manifest", "update-keys.json")
# On the root (ppupdate's paths) and on BOOT.
RELEASE_FILE = "etc/paperplane-release"
UPDATE_KEYS_FILE = "etc/paperplane-update-keys"
CARD_FILE = "card.txt"
# The card layout's number (common.LAYOUT: BOOT, SYSTEM-A, SYSTEM-B, GAMES and the boot control record) and the
# loader capability a system of this layout needs (ppslot: the loader starts the slot the record names).
LAYOUT_NUMBER = 1
LOADER_CAPS = ("ppslot",)
VERSION = re.compile(r"(\d{4})\.(\d{2})\.([1-9]\d{0,2})")
DEV_VERSION_MAX = 999
KEY_ROLES = ("release", "development")
KEY_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
HEX64 = re.compile(r"[0-9a-f]{64}")
CHIP_PINS = re.compile(r"chips/([a-z0-9][a-z0-9-]*)/chip\.json")


def version_sequence(version: str) -> int:
    """YYYY.MM.N -> YYYY*100000 + MM*1000 + N. Year 0000 with month 00 is a development version; any other year
    takes a month 01-12."""
    m = VERSION.fullmatch(version) if isinstance(version, str) else None
    if not m:
        raise BuildError(f"version {version!r} is not YYYY.MM.N (N 1-{DEV_VERSION_MAX})")
    year, month, n = (int(g) for g in m.groups())
    if (year == 0 and month != 0) or (year != 0 and not 1 <= month <= 12):
        raise BuildError(f"version {version!r}: month {month:02d} is not valid for year {year:04d}")
    return year * 100000 + month * 1000 + n


def is_development(version: str) -> bool:
    return version.startswith("0000.")


def _read_json(rel: str, root: str = None):
    where = rel.replace(os.sep, "/")
    try:
        with open(os.path.join(root or common.REPO_ROOT, rel), "rb") as fh:
            raw = fh.read()
        return json.loads(raw), common.sha256_bytes(raw), where
    except OSError as exc:
        raise BuildError(f"{where}: cannot read ({exc})")
    except ValueError as exc:
        raise BuildError(f"{where}: not JSON ({exc})")


def load_version(test_image: bool, dev_version=None, root: str = None) -> dict:
    """The image's version: manifest/release.json's (under root, default this repository) for a plain image,
    0000.00.<dev_version> (default 1) for a test image. dev_version is refused on a plain image. Returns {"version",
    "sequence", "development", "from", "release_json_sha256"}."""
    record, sha, where = _read_json(RELEASE_JSON, root)
    if not isinstance(record, dict) or set(record) != {"format", "version"} or record["format"] != 1:
        raise BuildError(f"{where}: needs exactly format (1) and version")
    release = record["version"]
    version_sequence(release)
    if is_development(release):
        raise BuildError(f"{where}: version {release} is a development version: a plain image takes a release")
    if not test_image:
        if dev_version is not None:
            raise BuildError("--dev-version goes with a test image (--test KIT): a plain image takes "
                             f"{where}'s version")
        return {"version": release, "sequence": version_sequence(release), "development": False,
                "from": where, "release_json_sha256": sha}
    n = 1 if dev_version is None else dev_version
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= DEV_VERSION_MAX:
        raise BuildError(f"--dev-version {n!r}: a whole number 1-{DEV_VERSION_MAX}")
    version = f"0000.00.{n}"
    if not is_development(version):
        raise BuildError(f"a test image takes a development version, not {version}")
    return {"version": version, "sequence": version_sequence(version), "development": True,
            "from": "--dev-version" if dev_version is not None else "--dev-version default (1)",
            "release_json_sha256": sha}


def load_keys(root: str = None) -> dict:
    """manifest/update-keys.json (under root, default this repository), checked: {"keys": [{"name", "role",
    "public"}], "sha256", "where"}. Names and keys each once."""
    record, sha, where = _read_json(UPDATE_KEYS_JSON, root)
    if not isinstance(record, dict) or set(record) - {"format", "comment", "keys"} or record.get("format") != 1 \
            or not isinstance(record.get("keys"), list):
        raise BuildError(f"{where}: needs format (1) and keys (a list), and an optional comment")
    names, publics = set(), set()
    for key in record["keys"]:
        if not (isinstance(key, dict) and set(key) == {"name", "role", "public"}
                and isinstance(key["name"], str) and KEY_NAME.fullmatch(key["name"])
                and key["role"] in KEY_ROLES and isinstance(key["public"], str) and HEX64.fullmatch(key["public"])):
            raise BuildError(f"{where}: each key has exactly name (lower-case letters, digits, _ and -), role "
                             f"({' or '.join(KEY_ROLES)}) and public (64 lower-case hex digits)")
        if key["name"] in names or key["public"] in publics:
            raise BuildError(f"{where}: key {key['name']} is listed twice (by name or by public key)")
        names.add(key["name"])
        publics.add(key["public"])
    return {"keys": record["keys"], "sha256": sha, "where": where}


def keys_text(keys: list, development: bool) -> str:
    """/etc/paperplane-update-keys: one "HEX NAME" line per trusted key, the release keys first, then (a test image
    only) the development keys. Empty when no key is trusted."""
    roles = KEY_ROLES if development else ("release",)
    return "".join(f"{k['public']} {k['name']}\n" for role in roles for k in keys if k["role"] == role)


def check_keys_file(text: str, keys: list, development: bool, where: str) -> list:
    """The staged keys file read back: every line a listed key; on a plain image no development key, by line or by
    public key. Returns the trusted keys' names."""
    dev_publics = {k["public"] for k in keys if k["role"] == "development"}
    by_public = {k["public"]: k for k in keys}
    names = []
    for line in text.splitlines():
        public = line.split(" ", 1)[0].lower()
        key = by_public.get(public)
        if key is None or line != f"{key['public']} {key['name']}":
            raise BuildError(f"/{where}: line {line!r} is not a key of {UPDATE_KEYS_JSON}")
        if not development and (public in dev_publics or key["role"] == "development"):
            raise BuildError(f"/{where}: a plain image trusts no development key, but it holds {key['name']}")
        names.append(key["name"])
    return names


def chip_name(pins: dict) -> str:
    m = CHIP_PINS.fullmatch(str(pins.get(common.CHIP_KEY)))
    if not m:
        raise BuildError(f"the pins' {common.CHIP_KEY} {pins.get(common.CHIP_KEY)!r} is not chips/<chip>/chip.json")
    return m.group(1)


def release_text(version: dict, device: str, chip: str) -> str:
    """/etc/paperplane-release: KEY=VALUE lines (ppupdate's and make_update.py's reader)."""
    return (f"VERSION={version['version']}\nSEQUENCE={version['sequence']}\nDEVICE={device}\nCHIP={chip}\n"
            f"LAYOUT={LAYOUT_NUMBER}\nLOADER={','.join(LOADER_CAPS)}\n")


def card_text(loader: str) -> str:
    """BOOT/card.txt: the card's layout and its loader, which no update replaces (ppupdate reads LAYOUT and
    LOADER_CAPS)."""
    if not (isinstance(loader, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", loader)):
        raise BuildError(f"loader name {loader!r} is not lower-case letters, digits and -")
    return f"LAYOUT={LAYOUT_NUMBER}\nLOADER={loader}\nLOADER_CAPS={','.join(LOADER_CAPS)}\n"


# ------------------------------------------------------------------ the step ---
# pipeline.build runs it after the boot module's load_boot (which names loader_name) and before the build id.

def load(*, dev_version=None, kit, loader_name, pins, **_):
    """The release facts of this image: its version (a test image: one built with a test kit), the release file's,
    the keys file's and card.txt's texts. The build id covers them (root.identify)."""
    device = os.path.basename(pins["device"]["path"])
    chip = chip_name(pins)
    version = load_version(kit is not None, dev_version)
    keys = load_keys()
    release = {
        "version": version,
        "device": device,
        "chip": chip,
        "release_text": release_text(version, device, chip),
        "keys_text": keys_text(keys["keys"], version["development"]),
        "keys": keys,
        "card_text": card_text(loader_name),
        "loader": loader_name,
    }
    return {"release": release}


def stage(stage_dir: str, release: dict, warnings: list) -> dict:
    """/etc/paperplane-release and /etc/paperplane-update-keys on the staged root (0644), the keys file then read
    back and checked (check_keys_file). Refused if either is there already. Returns the manifest's release part."""
    for rel, text in ((RELEASE_FILE, release["release_text"]), (UPDATE_KEYS_FILE, release["keys_text"])):
        target = os.path.join(stage_dir, *rel.split("/"))
        if os.path.lexists(target):
            raise BuildError(f"/{rel} is already on the root: only the builder writes it")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w") as fh:
            fh.write(text)
        os.chmod(target, 0o644)
    with open(os.path.join(stage_dir, *UPDATE_KEYS_FILE.split("/"))) as fh:
        staged = fh.read()
    trusted = check_keys_file(staged, release["keys"]["keys"], release["version"]["development"], UPDATE_KEYS_FILE)
    if not trusted:
        warnings.append(f"no update key is trusted: /{UPDATE_KEYS_FILE} is empty ({UPDATE_KEYS_JSON} lists no "
                        f"{'key' if release['version']['development'] else 'release key'}), so this system "
                        "installs no update file")
    version = release["version"]
    return {
        "version": version["version"],
        "sequence": version["sequence"],
        "development": version["development"],
        "version_from": version["from"],
        "release_json_sha256": version["release_json_sha256"],
        "device": release["device"],
        "chip": release["chip"],
        "release_file": {"path": "/" + RELEASE_FILE, "sha256": common.sha256_bytes(release["release_text"].encode()),
                         "text": release["release_text"]},
        "update_keys": {"path": "/" + UPDATE_KEYS_FILE, "sha256": common.sha256_bytes(staged.encode()),
                        "trusted": trusted, "from": release["keys"]["where"],
                        "from_sha256": release["keys"]["sha256"]},
        "card": {"path": f"BOOT/{CARD_FILE}", "loader": release["loader"],
                 "sha256": common.sha256_bytes(release["card_text"].encode()), "text": release["card_text"]},
    }
