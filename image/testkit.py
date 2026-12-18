"""PaperPlane's test kits: what makes a test image of a device's image.

A test image is the device's image built with --test KIT, a folder tests/kits/<name>/ whose kit.json says what it
adds (load_kit): the test words on the boot entries, the H700's boot sequence, the RK3326's test files on BOOT
(boot-extra.json), and the checks that keep test words off a plain image. The boot module writes BOOT from what this
module returns; a function that needs the boot module's names takes it as fam.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import json
import os
import re

from image import common
from image import testlibrary
from image.common import BuildError, sha256_bytes, sha256_file
from image.games import frontend_folder

# A kernel or test word: one plain word, letters, digits, _ . , : - / and one "=" (U-Boot's extlinux APPEND: no "$",
# quote or space comes from a record).
ARG_WORD = re.compile(r"([a-z][a-z0-9_.-]{0,40})(=[A-Za-z0-9_./,:-]{1,64})?")
# The test word every test image of the RK3326 carries in its extlinux files (the one test word the RK3326 takes: each
# boot writes its record to BOOT/logs).
TESTLOG_WORD = "pp_testlog=1"
TESTLOG_CHOICES = ("on", "off")
# A kit's name and an entry's name: lower-case letters, digits and -.
ENTRY_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")

SEQUENCE_LIST = "extlinux/sequence.txt"     # read by system/'s lib/paperplane/sequence.sh


SEQUENCE_STATE = "extlinux/sequence.state"


SEQUENCE_SCRIPT = "lib/paperplane/sequence.sh"


# A soak kit is one entry with about 30 boots; sequence.sh is_num takes up to 4 digits.
SEQUENCE_MAX_BOOTS = 99


SEQUENCE_MAX_ENTRIES = 16   # sequence.sh read_list


def check_overlay_args(field, where: str) -> dict:
    """The manifest's overlay_args: a list of {arg, why, evidence} with an optional
    kernel_config, the CONFIG_ symbols that must be y in the .config beside an entry's kernel for the
    word to do anything. Returns {word: [symbols]}."""
    if field is None:
        return {}
    if not isinstance(field, list) or not field:
        raise BuildError(f"{where} must be a non-empty list of objects with arg, why and evidence")
    out = {}
    for entry in field:
        if not isinstance(entry, dict) or not {"arg", "why", "evidence"} <= set(entry) <= \
                {"arg", "why", "evidence", "kernel_config"}:
            raise BuildError(f"{where}: each entry needs arg, why and evidence, and may name kernel_config")
        check_arg_entries([{k: entry[k] for k in ("arg", "why", "evidence")}], where)
        symbols = entry.get("kernel_config", [])
        if not isinstance(symbols, list) or not all(isinstance(y, str) and re.fullmatch(r"CONFIG_[A-Z0-9_]+", y)
                                                    for y in symbols):
            raise BuildError(f"{where}: {entry['arg']}: kernel_config must list CONFIG_ symbols")
        if entry["arg"] in out:
            raise BuildError(f"{where}: {entry['arg']} is given twice")
        out[entry["arg"]] = list(symbols)
    return out


def check_arg_entries(field, where: str) -> list:
    """A list of {arg, why, evidence}; returns the words in order."""
    if not isinstance(field, list) or not field:
        raise BuildError(f"{where} must be a non-empty list of objects with arg, why and evidence")
    words = []
    for entry in field:
        if not isinstance(entry, dict) or set(entry) != {"arg", "why", "evidence"}:
            raise BuildError(f"{where}: each entry needs exactly arg, why and evidence")
        for key in ("why", "evidence"):
            if not isinstance(entry[key], str) or not entry[key].strip():
                raise BuildError(f"{where}: {entry.get('arg')!r} has no {key}")
        words.append(entry["arg"])
    return words


# A kernel word an entry may give any whole number in a range (the manifest's entry_args item with "values":
# {"min", "max"} and a bare name as arg). Digits only and no leading zero, so no kernel parser reads it as
# octal or signed. No entry_args item has values at present; the mechanism stays for the next such test word.
RANGE_NAME = re.compile(r"[a-z][a-z0-9_]{0,40}")


RANGE_VALUE = re.compile(r"0|[1-9][0-9]{0,5}")


def check_entry_args(field, where: str) -> tuple:
    """The manifest's entry_args: the words of check_arg_entries, and items with "values": {"min": <n>,
    "max": <n>}, whose arg is a bare name (no "="): an entry may then give "<name>=<n>", n a whole number from min to max.
    Returns (words in order, {name: (min, max)})."""
    if not isinstance(field, list) or not field:
        raise BuildError(f"{where} must be a non-empty list of objects with arg, why and evidence")
    plain, ranges = [], {}
    for entry in field:
        if not (isinstance(entry, dict) and "values" in entry):
            plain.append(entry)
            continue
        if set(entry) != {"arg", "values", "why", "evidence"}:
            raise BuildError(f"{where}: an item with values needs exactly arg, values, why and evidence")
        check_arg_entries([{k: entry[k] for k in ("arg", "why", "evidence")}], where)
        name, values = entry["arg"], entry["values"]
        if not (isinstance(name, str) and RANGE_NAME.fullmatch(name)):
            raise BuildError(f"{where}: {name!r}: an item with values names the word alone (no \"=\")")
        if not (isinstance(values, dict) and set(values) == {"min", "max"}
                and all(isinstance(values[k], int) and not _is_bool(values[k]) for k in values)
                and 0 <= values["min"] <= values["max"] <= 999999):
            raise BuildError(f"{where}: {name}: values must be {{\"min\": <n>, \"max\": <n>}}, 0 <= min <= max")
        if name in ranges:
            raise BuildError(f"{where}: {name} is given twice")
        ranges[name] = (values["min"], values["max"])
    words = check_arg_entries(plain, where) if plain else []
    clash = sorted(n for n in ranges if any(w.split("=", 1)[0] == n for w in words))
    if clash:
        raise BuildError(f"{where}: {', '.join(clash)} is given both with values and as a word")
    return words, ranges


def check_word_needs(field, where: str) -> tuple:
    """An item of the manifest's frontend_args may carry "needs": a non-empty list of plain words that must be on
    the same entry (pp_sleeploop needs pp_testlog=1: the loop and the probe write test-only lines).
    Returns (the items without "needs", {word, or a ranged word's name: [needed words]}). load_device_record checks that
    each needed word is a word an entry may carry; load_entries_spec refuses an entry with the word and without them."""
    if not isinstance(field, list):
        return field, {}
    items, needs = [], {}
    for entry in field:
        if isinstance(entry, dict) and "needs" in entry:
            need = entry["needs"]
            if not (isinstance(need, list) and need and all(isinstance(w, str) and ARG_WORD.fullmatch(w) for w in need)
                    and len(set(need)) == len(need)):
                raise BuildError(f"{where}: {entry.get('arg')!r}: needs must be a non-empty list of plain words")
            if entry.get("arg") in need:
                raise BuildError(f"{where}: {entry.get('arg')} needs itself")
            needs[entry.get("arg")] = list(need)
            entry = {k: v for k, v in entry.items() if k != "needs"}
        items.append(entry)
    return items, needs


def range_word(word, ranges: dict):
    """(name, n) when word is "<name>=<n>" for a ranged entry word with n inside its range, else None."""
    if not isinstance(word, str) or "=" not in word:
        return None
    name, value = word.split("=", 1)
    if name not in ranges or not RANGE_VALUE.fullmatch(value):
        return None
    low, high = ranges[name]
    return (name, int(value)) if low <= int(value) <= high else None


def _is_bool(value) -> bool:
    return isinstance(value, bool)


# ------------------------------------------------------------------- kits ---

KIT_FILE = "kit.json"
KIT_KEYS = {"format", "name", "comment", "devices", "entries", "text_menu", "reboot_test", "soak_test", "readme",
            "kernels", "device_trees", "wireless", "bluetooth", "u_boot_variant", "sequence", "slot_test",
            "bt_audio_test", "test_library"}
# What only an H700 kit gives (its boot sequence of extlinux entries, or with "sequence": false one entry in the
# system's /boot as the plain image has it); a kit for the RK3326 is one entry of test words and, beside kit.json, the
# test files for BOOT (BOOT_EXTRA_SPEC).
KIT_H700_KEYS = {"readme", "kernels", "device_trees", "wireless", "bluetooth", "sequence", "bt_audio_test"}


def load_kit(kit_dir: str, device: str) -> dict:
    """A test kit: the folder kit_dir with its kit.json, {"format": 1, "name", "comment", "devices": [device names],
    "entries": [{"name", "args": [test words], "boots", "kernel", "dtb", "comment"}], "text_menu", "reboot_test" and
    "soak_test" and "slot_test" (system/'s text menu, reboot test, soak test and slot test on the root:
    common.root_extras), the RK3326's
    "u_boot_variant" (kit_u_boot_variant), and the H700's "readme" (the
    card's README.txt), "kernels", "device_trees" (default: the device's default pair), "wireless", "bluetooth"
    (default: as the plain image), "bt_audio_test" (the Bluetooth audio test's files and hooks: image/btaudio.py)}, and
    any kit's "test_library" (a game library unpacked onto GAMES on the first boot: image/testlibrary.py). Refused: no
    kit.json, not JSON, another format, a key it does not know or a value it refuses, a device the kit does not name.
    Returns {"dir", "where", "spec", "sha256", "name"}; the family reads the rest (kit_entries, kit_test_words)."""
    where = os.path.join(kit_dir, KIT_FILE)
    try:
        with open(where, "rb") as fh:
            raw = fh.read()
        spec = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise BuildError(f"test kit: cannot read {where}: {exc}")
    if not isinstance(spec, dict) or spec.get("format") != 1:
        raise BuildError(f"{where}: format must be 1")
    extra = sorted(set(spec) - KIT_KEYS)
    if extra:
        raise BuildError(f"{where}: {', '.join(extra)}: not a key of a kit ({', '.join(sorted(KIT_KEYS))})")
    if not (isinstance(spec.get("name"), str) and ENTRY_NAME.fullmatch(spec["name"])):
        raise BuildError(f"{where}: name must be lower-case letters, digits and -")
    devices = spec.get("devices")
    if not (isinstance(devices, list) and devices and all(isinstance(d, str) for d in devices)):
        raise BuildError(f"{where}: devices must list the devices the kit is for")
    if device not in devices:
        raise BuildError(f"{where}: the kit is for {', '.join(devices)}, not {device}")
    if not (isinstance(spec.get("entries"), list) and spec["entries"]):
        raise BuildError(f"{where}: entries must be a non-empty list")
    for key in ("text_menu", "reboot_test", "soak_test", "slot_test", "bt_audio_test"):
        if key in spec and not isinstance(spec[key], bool):
            raise BuildError(f"{where}: {key} must be true or false")
    if testlibrary.KIT_KEY in spec:
        testlibrary.check(spec[testlibrary.KIT_KEY], where)
    if "sequence" in spec and spec["sequence"] is not False:
        raise BuildError(f"{where}: sequence is false or absent (a kit's entries with boots are its sequence)")
    return {"dir": os.path.abspath(kit_dir), "where": where, "spec": spec, "sha256": sha256_bytes(raw),
            "name": spec["name"]}


def kit_test_words(kit: dict, testlog_word: str, frontend_words=()) -> tuple:
    """An RK3326 kit: one entry, whose args are the test words of its extlinux files (testlog_word: each boot writes
    its record; and with it any of frontend_words, the chip's frontend_args, which the frontend reads), each once, no
    boots and none of the H700's keys; the test files for BOOT are the kit folder's BOOT_EXTRA_SPEC, if it has one.
    Returns (test image?, the frontend words in the kit's order, the boot extra folder or None)."""
    spec, where = kit["spec"], kit["where"]
    h700 = sorted(KIT_H700_KEYS & set(spec))
    if h700:
        raise BuildError(f"{where}: {', '.join(h700)}: an H700 kit's keys (this device boots one extlinux entry)")
    if len(spec["entries"]) != 1:
        raise BuildError(f"{where}: one entry: this device boots one extlinux entry, no sequence")
    entry = spec["entries"][0]
    if not isinstance(entry, dict) or set(entry) - {"name", "args", "comment"}:
        raise BuildError(f"{where}: the entry has name, args and comment only")
    args = entry.get("args", [])
    allowed = [testlog_word, *frontend_words]
    if not isinstance(args, list) or any(a not in allowed for a in args) or len(set(args)) != len(args):
        raise BuildError(f"{where}: args {args!r}: only {', '.join(allowed)}, each once")
    words = [a for a in args if a != testlog_word]
    if words and testlog_word not in args:
        raise BuildError(f"{where}: {', '.join(words)} only with {testlog_word}: a test word goes on a test image")
    extra = kit["dir"] if os.path.isfile(os.path.join(kit["dir"], BOOT_EXTRA_SPEC)) else None
    return testlog_word in args, words, extra


# An RK3326 kit's U-Boot variant: a key of the chip's u_boot.variants (chips/rk3326/chip.json), checked there.
U_BOOT_VARIANT_NAME = re.compile(r"[A-Z][A-Za-z0-9]{0,7}")


def kit_u_boot_variant(kit: dict):
    """An RK3326 kit's u_boot_variant: the U-Boot variant its image carries in place of the device's (the boot
    module checks it against the chip's variants), or None. The images of two variants differ in the U-Boot slot
    only."""
    if kit is None or "u_boot_variant" not in kit["spec"]:
        return None
    name = kit["spec"]["u_boot_variant"]
    if not (isinstance(name, str) and U_BOOT_VARIANT_NAME.fullmatch(name)):
        raise BuildError(f"{kit['where']}: u_boot_variant {name!r} is not a variant name")
    return name


def kit_entries(kit: dict, device: dict, fam, slot: dict) -> dict:
    """An H700 kit's entries (load_entries_spec): the kit's entries, each on the default pair (slot: default.json's
    default slot, named on BOOT as the plain image names them, fam.default_entries) unless it names a kernel and a
    tree of the kit's own kernels and device_trees; the kit's readme; wireless and bluetooth as the kit says, else as
    the plain image has them (the caller sets them). The card's sequence, pp_entry words and one file per entry as
    for every test image."""
    spec, where = kit["spec"], kit["where"]
    if os.path.isfile(os.path.join(kit["dir"], BOOT_EXTRA_SPEC)):
        raise BuildError(f"{where}: {BOOT_EXTRA_SPEC}: test files for BOOT are the RK3326's")
    if "u_boot_variant" in spec:
        raise BuildError(f"{where}: u_boot_variant: an RK3326 kit's key (the H700 boots its default loader)")
    if slot is None:
        raise BuildError(f"{where}: the device has no default yet, so a kit has no pair to boot")
    plain = fam.default_entries({"default": slot, "spec": None, "where": where, "sha256": kit["sha256"]})
    (kname, kitem), = plain["kernels"].items()
    (tname, titem), = plain["device_trees"].items()
    entries = []
    for entry in spec["entries"]:
        if isinstance(entry, dict):
            entry = dict(entry)
            entry.setdefault("kernel", kname)
            entry.setdefault("dtb", tname)
        entries.append(entry)
    out = {"format": 1, "name": spec["name"], "kernels": spec.get("kernels", {kname: dict(kitem)}),
           "device_trees": spec.get("device_trees", {tname: dict(titem)}), "entries": entries,
           "readme": spec.get("readme")}
    for key in ("comment", "wireless", "bluetooth"):
        if key in spec:
            out[key] = spec[key]
    if spec.get("sequence") is False:
        # One entry, booted on every start from the system's /boot as the plain image's (fam.kernel_words): its own
        # file is extlinux.conf; pp_entry= still names it in the boot record.
        if len(entries) != 1:
            raise BuildError(f"{where}: a kit without a sequence has one entry")
        out.update(sequence=False, first_entry_own_file=False)
    entries = load_entries_spec(out, kit["sha256"], where, device, fam)
    entries["kit"] = {key: key in spec for key in ("wireless", "bluetooth")}
    return entries


def load_entries_spec(spec, sha256: str, where: str, device: dict, fam) -> dict:
    """The entries of an H700 test image: kernels, device trees, entries in order, the card's README text. Everything
    checked here except the files themselves."""
    if not isinstance(spec, dict) or spec.get("format") != 1:
        raise BuildError(f"{where}: format {spec.get('format')} is not one this builder knows")
    if not (isinstance(spec.get("name"), str) and ENTRY_NAME.fullmatch(spec["name"])):
        raise BuildError(f"{where}: name must be lower-case letters, digits and -")
    options = {"first_entry_own_file": True, "pp_entry_word": True, "sequence": True}
    for key in options:
        if key in spec:
            if not _is_bool(spec[key]):
                raise BuildError(f"{where}: {key} must be true or false")
            options[key] = spec[key]
    kernels = spec.get("kernels")
    trees = spec.get("device_trees")
    if not isinstance(kernels, dict) or not kernels or not isinstance(trees, dict) or not trees:
        raise BuildError(f"{where}: kernels and device_trees must be non-empty objects")
    boot_names = set()
    for name, item in list(kernels.items()) + list(trees.items()):
        if not fam.BOOT_FILE_NAME.fullmatch(name) or name in (fam.BOOT_README_NAME, fam.EXTLINUX_DIR) or name in boot_names:
            raise BuildError(f"{where}: {name!r} is not a usable BOOT file name, or is given twice")
        boot_names.add(name)
        if not isinstance(item, dict) or not isinstance(item.get("source"), str) or \
                item["source"].startswith("/") or ".." in item["source"].split("/"):
            raise BuildError(f"{where}: {name}: source must be a path inside the kernel folder")
    for name, item in kernels.items():
        allowed = {"source", "format", "unpacks_to", "comment", "fallback"}
        if set(item) - allowed:
            raise BuildError(f"{where}: {name}: unknown keys {sorted(set(item) - allowed)}")
        if "fallback" in item and item["fallback"] is not True:
            raise BuildError(f"{where}: {name}: fallback is true or absent")
        fmt = item.setdefault("format", "raw")
        if fmt not in device["kernel_formats"]:
            raise BuildError(f"{where}: {name}: format {fmt!r} is not one of {device['kernel_formats']} "
                             f"({device['where']} kernel_formats)")
        if (fmt == "raw") == ("unpacks_to" in item):
            raise BuildError(f"{where}: {name}: a compressed kernel names its raw Image in unpacks_to, "
                             "a raw one does not")
        if fmt != "raw" and (not isinstance(item["unpacks_to"], str) or item["unpacks_to"].startswith("/")
                             or ".." in item["unpacks_to"].split("/")):
            raise BuildError(f"{where}: {name}: unpacks_to must be a path inside the kernel folder")
    for name, item in trees.items():
        if set(item) - {"source", "hdmi", "comment"} or ("hdmi" in item and not _is_bool(item["hdmi"])):
            raise BuildError(f"{where}: {name}: a device tree has source and an optional hdmi true/false")
    entries = spec.get("entries")
    if not isinstance(entries, list) or not entries:
        raise BuildError(f"{where}: entries must be a non-empty list")
    allowed_args = set(device["entry_args"]) | set(device.get("frontend_args", [])) | set(device.get("overlay_args", {}))
    ranges = device.get("entry_ranges", {})
    franges = device.get("frontend_ranges", {})
    needs = device.get("word_needs", {})
    seen = set()
    for entry in entries:
        keys = {"name", "kernel", "dtb", "args", "boots", "comment"}
        if not isinstance(entry, dict) or set(entry) - keys:
            raise BuildError(f"{where}: each entry has name, kernel, dtb, args and boots")
        name = entry.get("name")
        if not (isinstance(name, str) and ENTRY_NAME.fullmatch(name)) or name in seen:
            raise BuildError(f"{where}: entry name {name!r}: lower-case letters, digits and -, once each")
        seen.add(name)
        if entry.get("kernel") not in kernels:
            raise BuildError(f"{where}: {name}: kernel {entry.get('kernel')!r} is not in kernels")
        if entry.get("dtb") not in trees:
            raise BuildError(f"{where}: {name}: dtb {entry.get('dtb')!r} is not in device_trees")
        args = entry.setdefault("args", [])
        if not isinstance(args, list) or any(a not in allowed_args
                                             and range_word(a, ranges) is None and range_word(a, franges) is None
                                             for a in args):
            some = sorted(allowed_args) + [f"{n}=<{low}..{high}>" for n, (low, high) in sorted({**ranges,
                                                                                                **franges}.items())]
            raise BuildError(f"{where}: {name}: args {args} must each be one of {device['where']} entry_args "
                             f"or {device['pins_file']} frontend_args or overlay_args {some}, where each word "
                             "has its why "
                             "and evidence")
        # A word that needs others on its entry (manifest frontend_args "needs": the loop and the probe's
        # words need pp_testlog=1).
        for a in args:
            key = a if a in needs else (range_word(a, franges) or (None,))[0]
            missing = [w for w in needs.get(key, []) if w not in args and not (w in franges and any(
                range_word(x, franges) and x.split("=", 1)[0] == w for x in args))]
            if missing:
                raise BuildError(f"{where}: {name}: {a} needs {', '.join(missing)} on the same entry ({device['pins_file']} "
                                 "frontend_args)")
        if options["sequence"]:
            boots = entry.get("boots")
            if not isinstance(boots, int) or _is_bool(boots) or not 1 <= boots <= SEQUENCE_MAX_BOOTS:
                raise BuildError(f"{where}: {name}: boots must be 1-{SEQUENCE_MAX_BOOTS}")
        elif "boots" in entry:
            raise BuildError(f"{where}: {name}: boots without a sequence")
    if options["sequence"] and len(entries) > SEQUENCE_MAX_ENTRIES:
        raise BuildError(f"{where}: at most {SEQUENCE_MAX_ENTRIES} entries in a sequence")
    if options["sequence"] and not (options["pp_entry_word"] and options["first_entry_own_file"]):
        raise BuildError(f"{where}: a sequence needs pp_entry_word and first_entry_own_file: sequence.sh "
                         "learns the entry from pp_entry and copies extlinux.conf.<entry> files")
    used_k = {e["kernel"] for e in entries}
    used_t = {e["dtb"] for e in entries}
    # A kernel on no entry may be carried for the fallback alone ("fallback": true; build() checks that
    # extlinux.conf.default boots it), so a card whose entries all run candidate kernels still holds the default pair.
    unused = [n for n in kernels if n not in used_k and not kernels[n].get("fallback")] + \
             [n for n in trees if n not in used_t]
    if unused:
        raise BuildError(f"{where}: {', '.join(unused)}: on no entry")
    both = [n for n in kernels if n in used_k and kernels[n].get("fallback")]
    if both:
        raise BuildError(f"{where}: {', '.join(both)}: fallback is for a kernel on no entry")
    readme = spec.get("readme")
    if not isinstance(readme, list) or not readme or not all(isinstance(l, str) for l in readme):
        raise BuildError(f"{where}: readme must be a list of lines")
    # "wireless": true stages the Wi-Fi files (the device data's wireless section); off by default.
    wireless = spec.get("wireless", False)
    if not _is_bool(wireless):
        raise BuildError(f"{where}: wireless must be true or false")
    # "bluetooth": true stages Bluetooth (the wireless section's bluetooth block); off by default.
    # It shares the chip and its host with Wi-Fi, so it needs "wireless": true.
    bluetooth = spec.get("bluetooth", False)
    if not _is_bool(bluetooth):
        raise BuildError(f"{where}: bluetooth must be true or false")
    if bluetooth and not wireless:
        raise BuildError(f"{where}: bluetooth needs wireless: the chip's Wi-Fi host powers its Bluetooth side")
    return {"spec": spec, "where": where, "sha256": sha256, "options": options,
            "kernels": kernels, "device_trees": trees, "entries": entries, "wireless": wireless,
            "bluetooth": bluetooth, "pins_file": device["pins_file"]}


def readme_text(entries: dict) -> str:
    """The card's README.txt: the file's lines, with @TESTS@ (the number of entries) and @BOOTS@
    (the sequence's boots plus the first boot, which sets up the card and does not count)."""
    text = "\n".join(entries["spec"]["readme"]) + "\n"
    if entries["options"]["sequence"]:
        total = sum(e["boots"] for e in entries["entries"]) + 1
        text = text.replace("@TESTS@", str(len(entries["entries"]))).replace("@BOOTS@", str(total))
    if "@" in text:
        raise BuildError(f"{entries['where']}: readme has a placeholder left")
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        raise BuildError(f"{entries['where']}: readme must be plain ASCII")
    return text


def sequence_files(entries: dict) -> dict:
    """sequence.txt ("<entry> <boots>") and the first sequence.state ("<entry> <good> <tries>
    <status>"), the formats sequence.sh reads."""
    names = [e["name"] for e in entries["entries"]]
    listing = "".join(f"{e['name']} {e['boots']}\n" for e in entries["entries"])
    state = "".join(f"{n} 0 0 pending\n" for n in names)
    return {SEQUENCE_LIST: listing.encode(), SEQUENCE_STATE: state.encode()}


TEST_WORD_PREFIX = "pp_"


def test_word_names(device: dict) -> set:
    """The names of the test words: PaperPlane's one list for every device, manifest/test-words.json
    (common.test_word_names, through load_pins and load_device_record). Every name of own_test_word_names
    must be in it (load_device_record refuses one that is not)."""
    return common.test_word_names(device["test_words"], device["family"])


def own_test_word_names(device: dict) -> set:
    """The test words of this family's own lists, from the manifest (and the boot section). A test word is a word of
    frontend_args, entry_args (the manifest's and the boot section's) or overlay_args whose name starts with pp_ (with
    a range or without). pm_async=off and the boot section's initcall_debug and log_buf_len=4M are not (kernel words
    with no pp_ name); nor is pp_entry=, the builder's own sequence word, set by options alone. Each must be in
    manifest/test-words.json (test_word_names)."""
    words = device["frontend_args"] + device["entry_args"] + list(device.get("overlay_args", {}))
    names = {w.split("=", 1)[0] for w in words}
    names |= set(device.get("frontend_ranges", {})) | set(device.get("entry_ranges", {}))
    names = {n for n in names if n.startswith(TEST_WORD_PREFIX)}
    return names


def check_plain_command_line(words: list, device: dict, where: str) -> None:
    """--default: the plain image's command line holds no test word (test_word_names: by name, any value) and no
    pp_entry= (on a card that holds it the power-off mounts BOOT for a sequence step). Refused, naming the words."""
    names = test_word_names(device)
    bad = [w for w in words if w.split("=", 1)[0] in names]
    if bad:
        lists = f"{common.TEST_WORDS}; {device['pins_file']}"
        raise BuildError(f"{where}: the plain image (--default) takes no test word, and its command line would carry "
                         f"{', '.join(bad)} ({lists} frontend_args, entry_args, overlay_args; "
                         f"the boot section's kernel_args): a test word goes on a test image's entry (--entries) only")
    entry = [w for w in words if w.split("=", 1)[0] == "pp_entry"]
    if entry:
        raise BuildError(f"{where}: the plain image (--default) takes no {', '.join(entry)}: pp_entry= marks a test image, "
                         "whose power-off mounts BOOT for its sequence")


def check_frontend_words(stage: str, frontend: dict, words: list) -> dict:
    """Each frontend word used on an entry ("name=value", manifest frontend_args) is read by the
    frontend: some file under its folder on the root holds "name=", or "name" as a whole C string
    (NUL on both sides): the menu's pp_cmdline_word(name, ...) takes the bare name and matches
    "name=" on /proc/cmdline itself (paperplane-menu src/platform/linux/platform_linux.c, pp_cmdline_word; such as
    pp_sleeploop, src/chip/h700/sleep_h700.c pp_sleeploop_word). Returns {word: [files]}."""
    found = {}
    for word in words:
        name = word.split("=", 1)[0]
        if not frontend:
            raise BuildError(f"{word}: a frontend word, and this image has no frontend to read it")
        top = os.path.join(stage, *frontend_folder(frontend).split("/"))
        hits = []
        for base, _dirs, names in os.walk(top):
            for fname in sorted(names):
                full = os.path.join(base, fname)
                if os.path.isfile(full) and not os.path.islink(full):
                    with open(full, "rb") as fh:
                        data = fh.read()
                    if f"{name}=".encode() in data or b"\0" + name.encode() + b"\0" in data:
                        hits.append("/" + os.path.relpath(full, stage).replace(os.sep, "/"))
        if not hits:
            raise BuildError(f"{word}: no file of the frontend (/{frontend_folder(frontend)}) holds \"{name}=\" or the "
                             f"string \"{name}\", so nothing would read it")
        found[word] = sorted(hits)
    return found


OVERLAY_WORD_DIR = "lib/paperplane"


def check_overlay_word_kernel(entry: dict, kernel: dict, device: dict, where: str) -> None:
    """An overlay word (manifest overlay_args) on an entry whose kernel lacks a config symbol
    the word needs (its kernel_config, from the .config beside the kernel) would do nothing: refused,
    as is such a word on a kernel with no .config."""
    for word in entry["args"]:
        need = device.get("overlay_args", {}).get(word)
        if not need:
            continue
        values = kernel.get("config_values")
        if values is None:
            raise BuildError(f"{where}: {word} needs {', '.join(need)}, and {kernel['name']} has no .config beside it")
        missing = [y for y in need if values.get(y) != "y"]
        if missing:
            raise BuildError(f"{where}: {word} would do nothing: {kernel['name']} has no {', '.join(y + '=y' for y in missing)}")


def check_overlay_words(stage: str, words: list) -> dict:
    """Each overlay word used on an entry ("name=value", manifest overlay_args) is read by the image's
    own scripts: some file of /lib/paperplane on the root holds "name=". Returns {word: [files]}."""
    found = {}
    top = os.path.join(stage, *OVERLAY_WORD_DIR.split("/"))
    for word in words:
        name = word.split("=", 1)[0]
        hits = []
        for fname in sorted(os.listdir(top)) if os.path.isdir(top) else []:
            full = os.path.join(top, fname)
            if os.path.isfile(full) and not os.path.islink(full):
                with open(full, "rb") as fh:
                    if f"{name}=".encode() in fh.read():
                        hits.append(f"/{OVERLAY_WORD_DIR}/{fname}")
        if not hits:
            raise BuildError(f"{word}: no file of /{OVERLAY_WORD_DIR} holds \"{name}=\", so nothing would read it")
        found[word] = hits
    return found


def check_sequence_facts(facts: dict, template: str, sequence: bool, fam) -> dict:
    """sequence.sh takes its folder, file names, entry-file size and first word from the device's facts
   : with PP_CAP_SEQUENCE 1 they must be what this builder writes (the
    extlinux folder and file, the one-sector limit, the template's first word); a build with a
    sequence needs PP_CAP_SEQUENCE 1. Returns the facts checked (empty with no sequence capability)."""
    if facts["PP_CAP_SEQUENCE"] != "1":
        if sequence:
            raise BuildError("a sequence needs PP_CAP_SEQUENCE 1 in the device's facts: sequence.sh reads its "
                             "names from them")
        return {}
    want = {"PP_SEQ_DIR": fam.EXTLINUX_DIR, "PP_SEQ_CONF": fam.EXTLINUX_NAME.rsplit("/", 1)[-1],
            "PP_SEQ_ENTRY_MAX": str(fam.EXTLINUX_MAX_BYTES), "PP_SEQ_LABEL": template.split("\n", 1)[0].split(" ", 1)[0]}
    wrong = [f"{key} {facts[key]!r}, this builder writes {value!r}" for key, value in want.items()
             if facts[key] != value]
    if wrong:
        raise BuildError(f"device facts: the sequence's names differ from what sequence.sh will find on BOOT: "
                         f"{'; '.join(wrong)}")
    return want


BOOT_EXTRA_SPEC = "boot-extra.json"


BOOT_EXTRA_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}(/[A-Za-z0-9][A-Za-z0-9._-]{0,63})?")


def load_boot_extra(extra_dir: str, reserved: set) -> dict:
    """Reads boot-extra.json: test files that go on BOOT beside the image's own, such as a
    test DTB or a ready-made extlinux file under another name, so a test needs no hand edits
    after the flash. Each file is listed with its SHA-256 and none may replace one of the
    image's own files or go in one of its folders (reserved, compared without case, as FAT does).
    Names may have one folder level, such as logs/X.

        {"format": 1, "label": "sdtest", "status": "...",
         "files": [{"name": "test.dtb", "source": "test.dtb", "sha256": "..."}]}
    """
    path = os.path.join(extra_dir, BOOT_EXTRA_SPEC)
    if not os.path.isfile(path):
        raise BuildError(f"no {BOOT_EXTRA_SPEC} in {extra_dir}")
    with open(path, "rb") as fh:
        raw = fh.read()
    spec = json.loads(raw)
    if spec.get("format") != 1:
        raise BuildError(f"{BOOT_EXTRA_SPEC}: format {spec.get('format')} is not one this builder knows")
    label = spec.get("label", "")
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", label) or len(label) > 16:
        raise BuildError(f"{BOOT_EXTRA_SPEC}: bad label {label!r}")
    root = os.path.realpath(extra_dir)
    if "boot_ini" in spec or "system_default" in spec:
        raise BuildError(f"{BOOT_EXTRA_SPEC}: boot_ini and system_default are gone: the image's boot files are the "
                         "builder's")
    file_names = {name.lower() for name in reserved}
    folder_names = set()
    files, dirs = [], []
    for item in spec.get("files", []):
        name, source, expected = item.get("name", ""), item.get("source", ""), item.get("sha256", "")
        if not BOOT_EXTRA_NAME.fullmatch(name) or ".." in name:
            raise BuildError(f"{BOOT_EXTRA_SPEC}: bad name {name!r}")
        low = name.lower()
        if low in file_names or low in folder_names:
            raise BuildError(f"{BOOT_EXTRA_SPEC}: {name} is already on BOOT")
        if "/" in name:
            folder = name.split("/")[0]
            if folder.lower() in file_names:
                raise BuildError(f"{BOOT_EXTRA_SPEC}: folder {folder} is also a file name")
            if folder.lower() not in folder_names:
                dirs.append(folder)
                folder_names.add(folder.lower())
        file_names.add(low)
        full = os.path.realpath(os.path.join(root, source))
        if os.path.isabs(source) or not full.startswith(root + os.sep) or not os.path.isfile(full):
            raise BuildError(f"{BOOT_EXTRA_SPEC}: {name}: source {source!r} is not a file in {extra_dir}")
        found = sha256_file(full)
        if found != expected:
            raise BuildError(f"{BOOT_EXTRA_SPEC}: {name}: hash {found}, expected {expected}")
        files.append((full, name, found))
    if not files:
        raise BuildError(f"{BOOT_EXTRA_SPEC}: no files")
    return {"spec": spec, "spec_sha256": sha256_bytes(raw), "label": label, "files": files, "dirs": dirs}


def choose_testlog(asked, frontend, boot_extra: bool) -> tuple:
    """(test image?, chosen by): --testlog on|off decides for one build; without it a test image is
    one with no frontend (the text menu, a diagnostic tool) or with --boot-extra (a test kit), and
    a frontend image is plain."""
    if asked is not None:
        if asked not in TESTLOG_CHOICES:
            raise BuildError(f"--testlog must be one of {', '.join(TESTLOG_CHOICES)}, not {asked!r}")
        return asked == "on", "--testlog"
    if boot_extra:
        return True, "default: --boot-extra is a test kit"
    if frontend is None:
        return True, "default: the text menu image is a test image"
    return False, "default: a frontend image is plain"


def find_test_words(text: str, names) -> list:
    """The test words (TEST_WORD_NAMES) given a value anywhere in a boot script, in order."""
    return [m.group(0) for m in re.finditer(r"(?<![A-Za-z0-9_])(pp_[a-z0-9_]+)=[^\s\"';]*", text)
            if m.group(1) in names]


def check_test_words(on_boot: dict, testlog: bool, names) -> dict:
    """A plain image carries no test word: every file of BOOT's extlinux folder (only the builder's: a --boot-extra
    file may not go there) is refused if it has one. Returns {file: [test words]} for the manifest."""
    found = {}
    for name in sorted(on_boot):
        if not name.lower().startswith("extlinux/"):
            continue
        words = find_test_words(on_boot[name].decode("ascii", "replace"), names)
        if words and not testlog:
            raise BuildError(f"a plain image carries no test word, but {name} has {' '.join(words)} "
                             "(build it as a test image: --testlog on)")
        found[name] = words
    return found
