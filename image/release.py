"""The image's release facts: its version, the system's /etc/paperplane-release, the card's BOOT/card.txt and the
update keys the system trusts (/etc/paperplane-update-keys). ppupdate (packages/ppupdate) reads all three; the update
file tool (tools/make_update.py) reads the release file from the image's system.

manifest/release.json: {"format": 2, "version": "MAJOR.MINOR.PATCH", "update_stable": URL, "update_beta": URL,
"update_files": URL/}.

Version: MAJOR.MINOR.PATCH, each 0-999 without leading zeros (at most 11 characters). A plain image takes
release.json's version, a release version (not 0.0.N); a test image (built with a test kit) takes the development
version 0.0.N, N 1-999 from the builder's dev_version (default 1). The sequence, the number ppupdate compares, is
MAJOR*1000000 + MINOR*1000 + PATCH, so every release (1000 and up) sorts above every development build (1-999). A plain
image with a development version and a test image with a release version are refused.

Update URLs (UPDATE_STABLE, UPDATE_BETA and UPDATE_FILES in the release file): the signed index of the Stable channel
and of the Beta channel, and the prefix every index's base= (the folder of its update files) must start with.
release.json's, all https://. A test image may name a test server instead with the builder's update_url, its address
(http:// or https://): the Stable index is <update_url>/paperplane.index, the Beta index <update_url>/beta.index and
the prefix <update_url>/ (tools/serve_updates.py serves that layout). The index URLs have the form ppupdate accepts
(update_url_scheme); the prefix is such a URL and one "/". After staging, the release file is read back and a plain
image whose URLs are not release.json's is refused.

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
# MAJOR.MINOR.PATCH: each part 0-999 without a leading zero.
VERSION = re.compile(r"(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})")
DEV_VERSION_MAX = 999
# The first release sequence (0.1.0): every development version 0.0.N sorts below it.
RELEASE_SEQUENCE_MIN = 1000
KEY_ROLES = ("release", "development")
KEY_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
HEX64 = re.compile(r"[0-9a-f]{64}")
# An update URL's form, ppupdate's url_scheme (packages/ppupdate/ppupdate.c): http(s)://host[:port][/segment]..., a host
# of ASCII letters, digits, dots and hyphens that starts and ends with a letter or digit, a port 1-65535 without a
# leading zero, segments of letters, digits and ._~- that are not "." or "..", no trailing slash, no user@, query,
# fragment or %; shorter than 512 bytes (ppupdate's URL_MAX). The files prefix is such a URL followed by one "/".
URL_FORM = re.compile(r"(https?)://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::([1-9][0-9]{0,4}))?"
                      r"((?:/[A-Za-z0-9._~-]+)*)")
UPDATE_URL_MAX = 511
# The release file's update lines, in the order written, and release.json's keys for them.
UPDATE_KEYS = (("UPDATE_STABLE", "update_stable"), ("UPDATE_BETA", "update_beta"), ("UPDATE_FILES", "update_files"))
# A test server's paths under its address (tools/serve_updates.py).
TEST_STABLE_INDEX, TEST_BETA_INDEX = "paperplane.index", "beta.index"
CHIP_PINS = re.compile(r"chips/([a-z0-9][a-z0-9-]*)/chip\.json")


def version_sequence(version: str) -> int:
    """MAJOR.MINOR.PATCH -> MAJOR*1000000 + MINOR*1000 + PATCH. 0.0.N (N 1-999) is a development version; 0.0.0 is
    no version."""
    m = VERSION.fullmatch(version) if isinstance(version, str) else None
    if not m:
        raise BuildError(f"version {version!r} is not MAJOR.MINOR.PATCH (each 0-999, no leading zeros)")
    major, minor, patch = (int(g) for g in m.groups())
    sequence = major * 1000000 + minor * 1000 + patch
    if not sequence:
        raise BuildError(f"version {version!r}: a development version is 0.0.N with N 1-{DEV_VERSION_MAX}")
    return sequence


def is_development(version: str) -> bool:
    """0.0.N, for a version version_sequence takes."""
    return version_sequence(version) < RELEASE_SEQUENCE_MIN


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


def update_url_scheme(url) -> str:
    """"https" or "http" for a URL of the form ppupdate accepts (URL_FORM above); None for any other value."""
    m = URL_FORM.fullmatch(url) if isinstance(url, str) and len(url) <= UPDATE_URL_MAX else None
    if not m or (m.group(2) and int(m.group(2)) > 65535):
        return None
    if any(seg in (".", "..") for seg in m.group(3).split("/")[1:]):
        return None
    return m.group(1)


def files_url_scheme(url) -> str:
    """update_url_scheme for a files prefix: a URL of that form followed by one "/", at most UPDATE_URL_MAX bytes."""
    if not isinstance(url, str) or len(url) > UPDATE_URL_MAX or not url.endswith("/"):
        return None
    return update_url_scheme(url[:-1])


def _url_scheme(key: str, url) -> str:
    return files_url_scheme(url) if key == "update_files" else update_url_scheme(url)


def _release_record(root: str = None):
    """manifest/release.json (under root, default this repository), checked: (record, sha256, where)."""
    record, sha, where = _read_json(RELEASE_JSON, root)
    keys = {"format", "version"} | {k for _, k in UPDATE_KEYS}
    if not isinstance(record, dict) or set(record) != keys or record["format"] != 2:
        raise BuildError(f"{where}: needs exactly format (2), version, update_stable, update_beta and update_files")
    for _, key in UPDATE_KEYS:
        if _url_scheme(key, record[key]) != "https":
            form = "https://host[:port][/path]/" if key == "update_files" else "https://host[:port][/path]"
            raise BuildError(f"{where}: {key} {record[key]!r} is not an https:// URL of the form {form} (letters, "
                             "digits and ._~- only)")
    return record, sha, where


def load_version(test_image: bool, dev_version=None, root: str = None) -> dict:
    """The image's version: manifest/release.json's (under root, default this repository) for a plain image,
    0.0.<dev_version> (default 1) for a test image. dev_version is refused on a plain image. Returns {"version",
    "sequence", "development", "from", "release_json_sha256"}."""
    record, sha, where = _release_record(root)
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
    version = f"0.0.{n}"
    if not is_development(version):
        raise BuildError(f"a test image takes a development version, not {version}")
    return {"version": version, "sequence": version_sequence(version), "development": True,
            "from": "--dev-version" if dev_version is not None else "--dev-version default (1)",
            "release_json_sha256": sha}


def load_update_urls(test_image: bool, update_url=None, root: str = None) -> dict:
    """The URLs the system checks for updates: release.json's (https://), or on a test image the ones under the
    builder's update_url (a test server's address, http:// or https://) when given. update_url is refused on a plain
    image. Returns {"update_stable", "update_beta", "update_files", "release_json": release.json's three, "from"}."""
    record, _, where = _release_record(root)
    release_json = {key: record[key] for _, key in UPDATE_KEYS}
    if update_url is None:
        return {**release_json, "release_json": release_json, "from": where}
    if not test_image:
        raise BuildError(f"--update-url goes with a test image (--test KIT): a plain image takes {where}'s update "
                         "URLs")
    if update_url_scheme(update_url) is None:
        raise BuildError(f"--update-url {update_url!r}: not http(s)://host[:port][/path] (letters, digits and ._~- "
                         "only; no user@, query, % or trailing slash)")
    urls = {"update_stable": f"{update_url}/{TEST_STABLE_INDEX}", "update_beta": f"{update_url}/{TEST_BETA_INDEX}",
            "update_files": f"{update_url}/"}
    if any(_url_scheme(key, url) is None for key, url in urls.items()):
        raise BuildError(f"--update-url {update_url!r}: too long (its URLs at most {UPDATE_URL_MAX} bytes)")
    return {**urls, "release_json": release_json, "from": "--update-url"}


def check_release_file(text: str, urls: dict, development: bool, where: str) -> dict:
    """The staged release file read back: exactly one line for each update URL, each of the form ppupdate accepts; on
    a plain image they are release.json's https URLs. Returns {release.json key: URL}."""
    found = {}
    for line_key, key in UPDATE_KEYS:
        values = [line[len(line_key) + 1:] for line in text.splitlines() if line.startswith(line_key + "=")]
        if len(values) != 1 or _url_scheme(key, values[0]) is None:
            raise BuildError(f"/{where}: needs exactly one {line_key} line of the form http(s)://host[:port][/path]"
                             + ("/" if key == "update_files" else ""))
        found[key] = values[0]
    if not development and found != urls["release_json"]:
        raise BuildError(f"/{where}: a plain image checks {RELEASE_JSON.replace(os.sep, '/')}'s https update URLs, "
                         f"not {', '.join(f'{k}={v}' for k, v in found.items())}")
    return found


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


def release_text(version: dict, device: str, chip: str, urls: dict) -> str:
    """/etc/paperplane-release: KEY=VALUE lines (ppupdate's and make_update.py's reader)."""
    return (f"VERSION={version['version']}\nSEQUENCE={version['sequence']}\nDEVICE={device}\nCHIP={chip}\n"
            f"LAYOUT={LAYOUT_NUMBER}\nLOADER={','.join(LOADER_CAPS)}\n"
            + "".join(f"{line_key}={urls[key]}\n" for line_key, key in UPDATE_KEYS))


def card_text(loader: str) -> str:
    """BOOT/card.txt: the card's layout and its loader, which no update replaces (ppupdate reads LAYOUT and
    LOADER_CAPS)."""
    if not (isinstance(loader, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", loader)):
        raise BuildError(f"loader name {loader!r} is not lower-case letters, digits and -")
    return f"LAYOUT={LAYOUT_NUMBER}\nLOADER={loader}\nLOADER_CAPS={','.join(LOADER_CAPS)}\n"


# ------------------------------------------------------------------ the step ---
# pipeline.build runs it after the boot module's load_boot (which names loader_name) and before the build id.

def load(*, dev_version=None, update_url=None, kit, loader_name, pins, **_):
    """The release facts of this image: its version and update URLs (a test image: one built with a test kit), the
    release file's, the keys file's and card.txt's texts. The build id covers them (root.identify)."""
    device = os.path.basename(pins["device"]["path"])
    chip = chip_name(pins)
    version = load_version(kit is not None, dev_version)
    urls = load_update_urls(kit is not None, update_url)
    keys = load_keys()
    release = {
        "version": version,
        "update_urls": urls,
        "device": device,
        "chip": chip,
        "release_text": release_text(version, device, chip, urls),
        "keys_text": keys_text(keys["keys"], version["development"]),
        "keys": keys,
        "card_text": card_text(loader_name),
        "loader": loader_name,
    }
    return {"release": release}


def stage(stage_dir: str, release: dict, warnings: list) -> dict:
    """/etc/paperplane-release and /etc/paperplane-update-keys on the staged root (0644), both then read back and
    checked (check_release_file, check_keys_file). Refused if either is there already. Returns the manifest's release
    part."""
    for rel, text in ((RELEASE_FILE, release["release_text"]), (UPDATE_KEYS_FILE, release["keys_text"])):
        target = os.path.join(stage_dir, *rel.split("/"))
        if os.path.lexists(target):
            raise BuildError(f"/{rel} is already on the root: only the builder writes it")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w") as fh:
            fh.write(text)
        os.chmod(target, 0o644)
    with open(os.path.join(stage_dir, *RELEASE_FILE.split("/"))) as fh:
        urls = check_release_file(fh.read(), release["update_urls"], release["version"]["development"],
                                  RELEASE_FILE)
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
        "update": urls,
        "update_from": release["update_urls"]["from"],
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
