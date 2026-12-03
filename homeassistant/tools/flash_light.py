#!/usr/bin/env python3
"""flash_light.py — blink one Govee light so you can find it in the house.

Read-only against the house until you ask for a flash. Stdlib only. The API key
is read from the environment, or from the first readable key file, and is never
printed.

Usage:
    flash_light.py list
    flash_light.py flash --device "00:11:22:33:44:55:66:77"
    flash_light.py flash --device "00:11:22:33:44:55:66:77" --blinks 5

Blink shape: full brightness, on 1.5 s, off 1.0 s, repeated. The light ends off.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

API = "https://openapi.api.govee.com/router/api/v1"
KEY_PATHS = (
    Path.home() / ".config/sovereign-home/govee.env",
    Path.home() / ".config/vigil/govee.env",
    Path.home() / ".config/sovereign-home/config.env",
)


def api_key(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    import os

    if os.environ.get("GOVEE_API_KEY"):
        return os.environ["GOVEE_API_KEY"]
    for path in KEY_PATHS:
        try:
            for line in path.read_text().splitlines():
                if line.startswith("GOVEE_API_KEY="):
                    value = line.split("=", 1)[1].strip()
                    if value:
                        return value
        except OSError:
            continue
    sys.exit("no Govee API key found; set GOVEE_API_KEY or write a key file")


def post(key: str, path: str, payload: dict) -> dict:
    body = json.dumps({"requestId": str(uuid.uuid4()),
                       "payload": payload}).encode()
    req = urllib.request.Request(
        API + path, data=body,
        headers={"Govee-API-Key": key, "Content-Type": "application/json",
                 "Accept": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as err:
        sys.exit("HTTP %s from %s" % (err.code, path))
    if data.get("code") != 200:
        sys.exit("API error %s: %s" % (data.get("code"), data.get("msg")))
    return data


def online(key: str, sku: str, device: str) -> bool | None:
    """Return True/False when the device reports reachability, else None."""
    data = post(key, "/device/state", {"sku": sku, "device": device})
    for cap in (data.get("payload") or {}).get("capabilities") or []:
        if cap.get("instance") == "online":
            return bool(cap.get("state", {}).get("value"))
    return None


def list_devices(key: str) -> None:
    req = urllib.request.Request(API + "/user/devices",
                                 headers={"Govee-API-Key": key,
                                          "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.load(resp)
    rows = [d for d in data.get("data") or []
            if (d.get("type") or "") == "devices.types.light"]
    for row in rows:
        print("%-22s %-8s %s" % (row.get("deviceName"), row.get("sku"),
                                 row.get("device")))
    print("\n%d light devices" % len(rows))


def control(key: str, sku: str, device: str, capability: dict) -> None:
    post(key, "/device/control",
         {"sku": sku, "device": device, "capability": capability})


def read_state(key: str, sku: str, device: str) -> dict:
    data = post(key, "/device/state", {"sku": sku, "device": device})
    values: dict = {}
    for cap in (data.get("payload") or {}).get("capabilities") or []:
        instance = cap.get("instance")
        if instance is not None:
            values[instance] = cap.get("state", {}).get("value")
    return values


def flash(key: str, sku: str, device: str, blinks: int, on: float, off: float,
          level: int) -> None:
    """Blink a light, then put it back exactly as it was."""
    before = read_state(key, sku, device)
    was_on = before.get("powerSwitch") == 1
    prior_level = int(before.get("brightness") or 100)
    prior_rgb = before.get("colorRgb")
    try:
        for index in range(blinks):
            control(key, sku, device,
                    {"type": "devices.capabilities.range",
                     "instance": "brightness", "value": level})
            control(key, sku, device,
                    {"type": "devices.capabilities.on_off",
                     "instance": "powerSwitch", "value": 1})
            time.sleep(on)
            control(key, sku, device,
                    {"type": "devices.capabilities.on_off",
                     "instance": "powerSwitch", "value": 0})
            print("blink %d/%d" % (index + 1, blinks), flush=True)
            if index < blinks - 1:
                time.sleep(off)
    finally:
        control(key, sku, device,
                {"type": "devices.capabilities.range",
                 "instance": "brightness", "value": prior_level})
        if prior_rgb is not None:
            control(key, sku, device,
                    {"type": "devices.capabilities.color_setting",
                     "instance": "colorRgb", "value": prior_rgb})
        control(key, sku, device,
                {"type": "devices.capabilities.on_off",
                 "instance": "powerSwitch", "value": 1 if was_on else 0})
        print("restored: %s, brightness %d" % ("on" if was_on else "off",
                                               prior_level), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["list", "flash"])
    parser.add_argument("--device")
    parser.add_argument("--sku", default="H6006")
    parser.add_argument("--blinks", type=int, default=3)
    parser.add_argument("--on", type=float, default=1.5)
    parser.add_argument("--off", type=float, default=1.0)
    parser.add_argument("--level", type=int, default=100)
    parser.add_argument("--key")
    args = parser.parse_args()

    key = api_key(args.key)
    if args.command == "list":
        list_devices(key)
        return
    if not args.device:
        sys.exit("flash needs --device")
    reachable = online(key, args.sku, args.device)
    if reachable is False:
        sys.exit("device is offline; check its power and Wi-Fi. Nothing was flashed.")
    flash(key, args.sku, args.device, args.blinks, args.on, args.off, args.level)


if __name__ == "__main__":
    main()
