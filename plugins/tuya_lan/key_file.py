"""Reads a Key File (see CONTEXT.md: Key File; ADR 0064): the CSV export of the community
`tuya-local-key` tool, which lists every device on a Smart Life / Tuya Smart account with its
device ID and local key.

The tool builds its columns from whatever Tuya returns, so columns are found by name, never by
position. Only `id` and `local_key` are required. The `ip` column is deliberately ignored: it's
the account's public internet address as Tuya last saw it, not the plug's address on the home
network. Pure (no I/O beyond decoding the bytes it's given), so it's easy to test.
"""
from __future__ import annotations

import csv
import io

from plugins.tuya_lan.identity import encode_external_id

MAX_BYTES = 1_000_000  # a Key File is a few KB per device; anything this big isn't one

# Tuya category codes this Plugin can read: single sockets, power strips, switches/relays.
PLUG_CATEGORIES = {"cz": "smart plug", "pc": "power strip", "kg": "switch"}
STRIP_CATEGORIES = {"pc"}

_SENSOR_CATEGORIES = {"wsdcg", "qxj", "co2bj", "hjjcy", "ywbj", "rqbj", "sj", "pir", "mcs"}


class KeyFileError(ValueError):
    """A problem with the file as a whole, worded for the person who uploaded it."""


def _skip_reason(category: str, is_sub: bool) -> str:
    if is_sub:
        return "it connects through a hub (Zigbee or Bluetooth), so it can't be reached directly on your network"
    if category in _SENSOR_CATEGORIES:
        return "Tuya sensors aren't read automatically yet; add it as a Manual Sensor"
    return "it isn't a plug, power strip, or switch"


def parse_key_file(content: bytes) -> dict:
    """Returns {"devices": [...], "skipped": [...]}. Each device: external_id (outlet 1 of the
    device), suggested_name, summary, plugin_config {"local_key", "ip_address": None}, is_strip.
    Each skipped entry: {"name", "reason"}. Raises KeyFileError if this isn't a Key File."""
    if len(content) > MAX_BYTES:
        raise KeyFileError("That file is too big to be a Key File. Export the CSV from the tool's page and try again.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise KeyFileError("That isn't a CSV file. Export the CSV from the tool's page and try again.") from None
    reader = csv.DictReader(io.StringIO(text, newline=""))
    columns = {c.strip().lower() for c in (reader.fieldnames or [])}
    if not {"id", "local_key"} <= columns:
        raise KeyFileError(
            "That doesn't look like a Key File: it needs \"id\" and \"local_key\" columns. "
            "Export the CSV from the tuya-local-key tool's page and try again."
        )

    devices, skipped, seen = [], [], set()
    for raw in reader:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        device_id = row.get("id", "")
        if not device_id or device_id in seen:
            continue
        seen.add(device_id)
        name = row.get("name") or row.get("product_name") or device_id
        category = row.get("category", "").lower()
        is_sub = row.get("sub", "").lower() in {"true", "1", "yes"}
        if is_sub or category not in PLUG_CATEGORIES:
            skipped.append({"name": name, "reason": _skip_reason(category, is_sub)})
            continue
        local_key = row.get("local_key", "")
        if not local_key:
            skipped.append({"name": name, "reason": "Tuya didn't include a local key for it"})
            continue
        kind = PLUG_CATEGORIES[category]
        product = row.get("product_name")
        is_strip = category in STRIP_CATEGORIES
        summary = f"{kind}{f' ({product})' if product else ''}"
        if is_strip:
            summary += ". Add it with Add Plug Group"
        devices.append({
            "external_id": encode_external_id(device_id, "1"),
            "suggested_name": name,
            "summary": summary,
            "plugin_config": {"local_key": local_key, "ip_address": None},
            "is_strip": is_strip,
        })
    if not devices and not skipped:
        raise KeyFileError("That Key File has no devices in it. Check the tool's page lists your plugs, then export again.")
    return {"devices": devices, "skipped": skipped}
