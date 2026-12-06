"""tuya_lan's discovery and import hooks — see docs/plugin-standard.md (discover.py), CONTEXT.md:
Known Device, Key File; ADR 0061, ADR 0064. Runs inside the web process.

Nothing here talks to Tuya's cloud. Keys arrive only through an imported Key File
(parse_import). Scan (discover) is a local network check against those keys: a broadcast scan
finds Tuya devices on this network, and a quick status call to each one we hold a key for
confirms the key still works (it changes when a plug is re-paired or reset). Read-only: it never
switches anything.
"""
from __future__ import annotations

import asyncio

from plugins.tuya_lan.identity import decode_external_id, encode_external_id
from plugins.tuya_lan.key_file import parse_key_file

_SCAN_RETRIES = 20  # tinytuya listens about one second per retry; Tuya plugs broadcast every few seconds
# tinytuya error codes meaning the plug answered but its reply couldn't be decrypted with our key:
# 904 "Unexpected Payload" (what a v3.3 plug gives for a wrong key, checked on real hardware) and
# 914 "Check device key or version". Network failures are other codes (901 connect, 905 timeout).
_KEY_REJECTED = {"904", "914"}


def parse_import(content: bytes) -> dict:
    """The Settings page's Key File import (manifest device_import). See key_file.parse_key_file."""
    return parse_key_file(content)


def device_of(external_id: str) -> str:
    """Which physical device an External ID belongs to: every outlet of a power strip shares one
    device ID and one key, so a new key from a Key File applies to all of them."""
    return decode_external_id(external_id)[0]


def _scan_network() -> dict[str, tuple[str, str]]:
    import tinytuya
    # poll=False: never read a devices.json from the working folder, just listen for broadcasts.
    found = tinytuya.deviceScan(verbose=False, maxretry=_SCAN_RETRIES, poll=False)
    network = {}
    for ip, info in (found or {}).items():
        device_id = info.get("gwId") or info.get("id")
        if device_id:
            network[device_id] = (ip, str(info.get("version") or "3.3"))
    return network


def _check_key(device_id: str, ip: str, local_key: str, version: str) -> str:
    """"ok", "rejected" (key out of date), or "silent" (found, but didn't answer)."""
    import tinytuya
    try:
        device = tinytuya.OutletDevice(device_id, ip, local_key, version=float(version))
        device.set_socketTimeout(3)
        device.set_socketRetryLimit(1)
        status = device.status() or {}
    except Exception:
        return "silent"
    if "dps" in status:
        return "ok"
    return "rejected" if str(status.get("Err")) in _KEY_REJECTED else "silent"


async def discover(settings: dict[str, str], known_devices: list[dict] | None = None) -> list[dict]:
    known: dict[str, dict] = {}
    for device in known_devices or []:
        device_id = device_of(device["external_id"])
        key = (device.get("plugin_config") or {}).get("local_key")
        entry = known.setdefault(device_id, {"external_id": device["external_id"], "name": device["name"], "key": None})
        if key and not entry["key"]:
            entry["key"] = key
        if not device.get("registered"):  # prefer the Known Device's own entry over an outlet row
            entry.update(external_id=device["external_id"], name=device["name"])

    network = await asyncio.to_thread(_scan_network)
    checks = {
        device_id: asyncio.to_thread(_check_key, device_id, ip, known[device_id]["key"], version)
        for device_id, (ip, version) in network.items()
        if device_id in known and known[device_id]["key"]
    }
    outcomes = dict(zip(checks, await asyncio.gather(*checks.values())))

    results = []
    for device_id, entry in known.items():
        if device_id in network:
            ip = network[device_id][0]
            outcome = outcomes.get(device_id)
            if outcome == "ok":
                summary = f"Found on your network at {ip}. Key works."
            elif outcome == "rejected":
                summary = f"Found at {ip}, but its key is out of date. Import a fresh Key File."
            elif outcome == "silent":
                summary = f"Found at {ip}, but it didn't answer. Scan again in a minute."
            else:
                summary = f"Found at {ip}, but there's no key for it. Import a fresh Key File."
        else:
            summary = "Not found on your network. Is it unplugged or offline?"
        results.append({
            "external_id": entry["external_id"],
            "suggested_name": entry["name"],
            "summary": summary,
            "plugin_config": None,  # naming from a scan never overwrites the imported key
        })
    for device_id, (ip, _version) in network.items():
        if device_id not in known:
            results.append({
                "external_id": encode_external_id(device_id, "1"),
                "suggested_name": f"Tuya device at {ip}",
                "summary": f"On your network at {ip}, but not in your Key File. Export a fresh Key File and import it.",
                "plugin_config": None,
            })
    return results


def registration_fields(external_id: str, plugin_config: dict | None) -> dict[str, str]:
    """What an Add Plug/Add Plug Group form's fields should be filled with for this Known Device."""
    device_id, dps_key = decode_external_id(external_id)
    config = plugin_config or {}
    return {
        "tuya_device_id": device_id,
        "switch_dps_key": dps_key,
        "tuya_local_key": config.get("local_key") or "",
        "tuya_ip_address": config.get("ip_address") or "",
    }
