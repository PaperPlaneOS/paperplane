"""A device's data: its chip's defaults merged with its own values.

chips/<chip>/chip.json holds what every device of the chip shares (family, device_defaults); devices/<name>/device.json
only what the device names and the values where it differs. load() checks both against schema/, merges them (objects
key by key, a null removes the chip's value, anything else replaces it) and checks the merged view.

Device facts: the merged view as the PP_KEY values of /etc/paperplane-device (common.py DEVICE_FACT_KEYS), which the
device's scripts and the menu read: one to one from the data (FACT_SOURCES), except PP_DEVICE, PP_CAP_SEQUENCE,
PP_CAP_WIFI and PP_CAP_WIFI_HOST, which are derived.

Not a script. Host only; standard library and image/schema.py. Raises DeviceDataError (common.device_data turns it
into BuildError).
"""

from __future__ import annotations

import hashlib
import json
import os
import re

from image import schema as schema_lib

SCHEMA_DIR = "schema"
DEVICE_SCHEMA = "device.schema.json"
CHIP_SCHEMA = "chip.schema.json"
DEVICE_FILE = "device.json"
CHIP_FILE = "chip.json"
DEVICE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


class DeviceDataError(ValueError):
    pass


def merge(base, over):
    """over on base: objects merge key by key, a null in over removes the key, anything else replaces."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for key, value in over.items():
            if value is None:
                out.pop(key, None)
            elif key in out:
                out[key] = merge(out[key], value)
            else:
                out[key] = value
        return out
    return over


def _without_nulls(obj):
    if isinstance(obj, dict):
        return {k: _without_nulls(v) for k, v in obj.items() if v is not None}
    return obj


def canonical_sha256(obj) -> str:
    """The SHA-256 of obj as canonical JSON (sorted keys, no spaces): a section's identity in the build id."""
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


def _read(repo_root: str, rel: str):
    path = os.path.join(repo_root, *rel.split("/"))
    if not os.path.isfile(path):
        raise DeviceDataError(f"{rel}: no such file")
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        return json.loads(raw), raw
    except ValueError as exc:
        raise DeviceDataError(f"{rel}: not JSON ({exc})")


def _check(instance, schemas, ref: str, where: str, partial: bool = False) -> None:
    try:
        found = schema_lib.check(instance, schemas, ref, partial)
    except schema_lib.SchemaError as exc:
        raise DeviceDataError(f"schema: {exc}")
    if found:
        more = f" (and {len(found) - 1} more)" if len(found) > 1 else ""
        raise DeviceDataError(f"{where}: {found[0]}{more} ({SCHEMA_DIR}/{ref.partition('#')[0]})")


def chip_file(device_record: dict) -> str:
    return f"chips/{device_record['chip']}/{CHIP_FILE}"


def load_chip(repo_root: str, chip: str, schemas=None) -> dict:
    """chips/<chip>/chip.json, checked against chip.schema.json."""
    schemas = schemas or schema_lib.Schemas(os.path.join(repo_root, SCHEMA_DIR))
    rel = f"chips/{chip}/{CHIP_FILE}"
    record, _raw = _read(repo_root, rel)
    _check(record, schemas, CHIP_SCHEMA, rel)
    return record


def load(repo_root: str, device: str) -> dict:
    """The device's data: {"device", "chip", "family", "where" (its device.json), "chip_where", "record" (device.json
    as read), "sha256" (device.json's bytes), "data" (the merged view), "data_sha256" (canonical_sha256 of data),
    "facts" ({PP_KEY: value}), "defaults" (the chip's device_defaults)}."""
    if not DEVICE_NAME.fullmatch(device or ""):
        raise DeviceDataError(f"device {device!r} is not a folder name of devices/")
    schemas = schema_lib.Schemas(os.path.join(repo_root, SCHEMA_DIR))
    where = f"devices/{device}/{DEVICE_FILE}"
    record, raw = _read(repo_root, where)
    # A null is the merge's "remove the chip's value" (merge), not a value: the file is checked without them, and as a
    # part (its sections may give only some keys); the merged view below is checked whole.
    _check(_without_nulls(record), schemas, DEVICE_SCHEMA, where, partial=True)
    for key in schemas.file(DEVICE_SCHEMA)["required"]:
        if key not in record:
            raise DeviceDataError(f"{where}: {key} is missing ({SCHEMA_DIR}/{DEVICE_SCHEMA})")
    chip_where = chip_file(record)
    chip = load_chip(repo_root, record["chip"], schemas)
    own = {k: v for k, v in record.items() if k not in ("format", "chip", "pins")}
    data = merge(chip["device_defaults"], own)
    view = dict(data, format=record["format"], chip=record["chip"], pins=record["pins"])
    _check(view, schemas, DEVICE_SCHEMA, f"{where} with {chip_where} device_defaults")
    _check(view, schemas, DEVICE_SCHEMA + "#/$defs/complete", f"{where} with {chip_where} device_defaults")
    check_wifi_host(data, f"{where} with {chip_where} device_defaults")
    return {"device": device, "chip": record["chip"], "family": chip["family"], "where": where,
            "chip_where": chip_where, "record": record, "defaults": chip["device_defaults"],
            "sha256": hashlib.sha256(raw).hexdigest(), "data": data, "data_sha256": canonical_sha256(data),
            "facts": facts(device, data)}


def source_of(loaded: dict, dotted: str) -> str:
    """Where a section of the merged view comes from (load's result; dotted: "wireless", "boot.reboot_sd_powercut"),
    for the comment lines of the files the builder writes from it: the device's file, the chip's defaults, or both
    ("devices/a10mini-v4/device.json wireless with chips/rk3326/chip.json device_defaults.wireless")."""
    parts = []
    if _get(loaded["record"], dotted) is not None:
        parts.append(f"{loaded['where']} {dotted}")
    if _get(loaded["defaults"], dotted) is not None:
        parts.append(f"{loaded['chip_where']} device_defaults.{dotted}")
    return " with ".join(parts) or f"{loaded['where']} {dotted}"


def check_wifi_host(data: dict, where: str) -> None:
    """A Wi-Fi host (wifi.sdio_host_node: PP_CAP_WIFI_HOST, the host ppwifi unbinds while Wi-Fi is off) only with an
    SDIO wireless section: a device without Wi-Fi ("wireless": null) or with USB Wi-Fi removes it too
    ("wifi": {"sdio_host_node": null})."""
    host = _get(data, "wifi.sdio_host_node")
    bus = _get(data, "wireless.bus")
    if host and bus != "sdio":
        has = f"a {bus} wireless section" if "wireless" in data else "no wireless section"
        raise DeviceDataError(f"{where}: wifi.sdio_host_node {host} but {has}: a Wi-Fi host goes with SDIO Wi-Fi "
                              "(remove it with \"wifi\": {\"sdio_host_node\": null})")


# ------------------------------------------------------------------- facts ---

def _flag(value) -> str:
    return "1" if value else "0"


def _words(value, sep=" ") -> str:
    return sep.join(value or [])


def _get(data: dict, dotted: str):
    node = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


# The facts file's keys (common.py DEVICE_FACT_KEYS, the same order) and where each comes from: a dotted path of the
# merged view and how it is written, or a function of (device, data) for a derived one.
FACT_SOURCES = (
    ("PP_DEVICE", lambda dev, d: dev),
    ("PP_TITLE", ("title", str)),
    ("PP_INPUT_JOYPAD", ("input.joypad", str)),
    ("PP_INPUT_POWER", ("input.power_key", str)),
    ("PP_KEY_SELECT", ("input.select_code", str)),
    ("PP_KEY_START", ("input.start_code", str)),
    ("PP_KEY_X", ("input.x_code", str)),
    ("PP_KEY_Y", ("input.y_code", str)),
    ("PP_BACKLIGHT_FALLBACK", ("display.backlight_fallback", str)),
    ("PP_RESTART_WORD", ("restart_word", str)),
    ("PP_LOADER_KIND", ("loader.kind", str)),
    ("PP_LOADER_SLOT_SECTOR", ("loader.slot_sector", str)),
    ("PP_LOADER_READ", ("loader.read", str)),
    ("PP_CAP_SDTUNE", ("capabilities.sd_tuning_cache", _flag)),
    ("PP_CAP_SEQUENCE", lambda dev, d: _flag("sequence" in d)),
    ("PP_SEQ_DIR", ("sequence.dir", str)),
    ("PP_SEQ_CONF", ("sequence.conf", str)),
    ("PP_SEQ_ENTRY_MAX", ("sequence.entry_max_bytes", str)),
    ("PP_SEQ_LABEL", ("sequence.label", str)),
    ("PP_CAP_REBOOT_TEST", ("capabilities.reboot_test", _flag)),
    ("PP_CAP_WIFI_HOST", lambda dev, d: _flag(_get(d, "wifi.sdio_host_node"))),
    ("PP_WIFI_KEEP_LEASE", ("wifi.keep_lease", _flag)),
    ("PP_WIFI_ASK_ADDRESS", ("wifi.ask_address", _flag)),
    ("PP_WIFI_CHANNEL_FIRST", ("wifi.channel_first", _flag)),
    ("PP_RECORD_DEVFREQ", ("record.devfreq", _words)),
    ("PP_RECORD_MIXER", ("record.mixer", lambda m: f"{m['card']} {m['control']}")),
    ("PP_RECORD_LIBPATH", ("record.mixer_libpath", lambda v: _words(v, ":"))),
    ("PP_RECORD_NODES", ("record.nodes", _words)),
    ("PP_RECORD_MMC_GLOB", ("record.mmc_glob", str)),
    ("PP_RECORD_REGULATORS", ("record.regulators", _words)),
    ("PP_RECORD_SUPPLIES", ("record.supplies", _words)),
    ("PP_RECORD_ALWAYS", ("record.always", _words)),
    ("PP_GPU_MODULES", ("gpu_modules", _words)),
    ("PP_SLEEP_STUB_REGS", ("sleep_stub_regs", _words)),
    ("PP_WIFI_HOST_NODE", ("wifi.sdio_host_node", str)),
    ("PP_CAP_LID", ("capabilities.lid", _flag)),
    ("PP_CAP_JACK_SPEAKER", ("capabilities.jack_speaker", _flag)),
    ("PP_CAP_SLEEP_ON_CHARGER", ("capabilities.sleep_on_charger", _flag)),
    ("PP_CAP_READAHEAD", ("capabilities.readahead", _flag)),
    ("PP_CAP_SPEAKER_WARMUP", ("capabilities.speaker_warmup", _flag)),
    ("PP_CAP_TEXT_MENU", ("capabilities.text_menu", _flag)),
    ("PP_TEXT_SIZE", ("display.text_size", str)),
    ("PP_DEVICE_NAME", ("name", str)),
    ("PP_CAP_WIFI", lambda dev, d: _flag("wireless" in d)),
    # The TV output and Bluetooth controllers, read by the menu (one custom menu for every chip).
    ("PP_CAP_HDMI", lambda dev, d: _flag(_get(d, "capabilities.hdmi"))),
    ("PP_CAP_BLUETOOTH", lambda dev, d: _flag(_get(d, "wireless.bluetooth"))),
    # The analog sticks the device has (none given: the menu takes what the joypad reports).
    ("PP_CAP_STICKS", ("capabilities.sticks", str)),
)


def facts(device: str, data: dict) -> dict:
    """{PP_KEY: value} of the merged view, in FACT_SOURCES's order; a missing optional value is ""."""
    out = {}
    for key, source in FACT_SOURCES:
        if callable(source):
            out[key] = source(device, data)
        else:
            path, write = source
            value = _get(data, path)
            out[key] = "" if value is None else write(value)
    return out
