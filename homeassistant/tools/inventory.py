#!/usr/bin/env python3
"""inventory.py — enumerate every device you own, on every surface that can see it.

The problem this solves: your devices are named in five registries that never
talked to each other. You cannot fix naming inside any one app. You need one
list, from all of them, before you can assign one canonical name per device.

Stdlib only. Read-only. It never renames anything.

Usage:
    inventory.py sonos                  # Sonos zones, with duplicates flagged
    inventory.py streams                # camera stream paths from mediamtx.yml
    inventory.py govee                  # Govee: cloud names joined to LAN addresses
    inventory.py ha --url URL --token T # entities from a live Home Assistant
    inventory.py worksheet              # merge everything -> naming worksheet
    inventory.py worksheet --out naming-worksheet.yml

Sources are optional. Anything unreachable is reported as a gap, not an error.

The Govee API key is read from the environment, or from the first readable file
in GOVEE_KEY_PATHS. It is never written anywhere and never printed.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SONOS_PROBE = "192.0.2.20"

MEDIAMTX_PATHS = (
    "/run/vigil/mediamtx.yml",
    "/etc/mediamtx.yml",
    "/opt/mediamtx/mediamtx.yml",
)

GOVEE_API = "https://openapi.api.govee.com/router/api/v1"

# The key lives outside every repo, following the mediamtx.env convention.
GOVEE_KEY_PATHS = (
    Path.home() / ".config/vigil/govee.env",
    Path.home() / ".config/sovereign-home/govee.env",
    Path.home() / ".config/sovereign-home/config.env",
)

# Govee LAN protocol ports.
GOVEE_MCAST = "239.255.255.250"
GOVEE_SCAN_PORT = 4001
GOVEE_REPLY_PORT = 4002
GOVEE_CTRL_PORT = 4003

# Port fingerprints used to classify an unknown host.
FINGERPRINTS = {
    1400: "Speaker (Sonos)",
    554: "Camera (RTSP)",
    631: "Printer (IPP)",
    62078: "Phone (iOS)",
    1883: "MQTT broker",
    8123: "Home Assistant",
}

PROBE_PORTS = tuple(FINGERPRINTS) + (80, 443, 22)


# ── helpers ──────────────────────────────────────────────────────────────

def norm_mac(mac):
    """Canonicalise a MAC so cloud and LAN values compare equal.

    The Govee cloud returns '9D:FA:85:EB:D3:00:8B:FF'; the LAN scan returns
    '1F:80:C5:32:32:36:72:4E'. Both are 8-byte, uppercase, colon-separated —
    but normalising means a case or separator difference can never silently
    break the join.
    """
    h = re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


def infer_area(name, areas):
    """Best-effort area from a device name, e.g. 'Kitchen Light' -> Kitchen.

    Longest match wins, so 'Guest Bedroom' beats 'Bedroom'.
    """
    low = (name or "").lower()
    for a in sorted(areas, key=len, reverse=True):
        if a.lower() in low:
            return a
    return ""


# ── Sonos ────────────────────────────────────────────────────────────────

def _soap(ip, path, service, action, inner=""):
    body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        '<u:%s xmlns:u="urn:schemas-upnp-org:service:%s">%s</u:%s>'
        "</s:Body></s:Envelope>" % (action, service, inner, action)
    ).encode()
    req = urllib.request.Request(
        "http://%s:1400%s" % (ip, path), data=body,
        headers={"Content-Type": 'text/xml; charset="utf-8"',
                 "SOAPAction": '"urn:schemas-upnp-org:service:%s#%s"' % (service, action)},
        method="POST")
    with urllib.request.urlopen(req, timeout=8) as r:
        return r.read().decode("utf-8", "replace")


def sonos_zones(probe=SONOS_PROBE):
    """Every zone member with its name, UUID, address and model."""
    raw = _soap(probe, "/ZoneGroupTopology/Control", "ZoneGroupTopology:1",
                "GetZoneGroupState")
    m = re.search(r"<ZoneGroupState>(.*?)</ZoneGroupState>", raw, re.S)
    state = html.unescape(m.group(1)) if m else ""

    zones = []
    for mem in re.findall(r"<ZoneGroupMember\b[^>]*/?>", state):
        def attr(name):
            mm = re.search(r'%s="([^"]*)"' % name, mem)
            return mm.group(1) if mm else ""
        loc = attr("Location")
        ip = re.sub(r"^http://([^:]+):.*$", r"\1", loc) if loc else ""
        zones.append({
            "name": attr("ZoneName"),
            "uuid": attr("UUID"),
            "ip": ip,
            "model": attr("ModelName") or attr("Model"),
            "invisible": attr("Invisible") == "1",
        })
    return zones


# ── camera streams ───────────────────────────────────────────────────────

def mediamtx_streams(paths=MEDIAMTX_PATHS):
    """Stream path names from a mediamtx config, if one is readable."""
    for p in paths:
        path = Path(p)
        if not path.exists():
            continue
        try:
            text = path.read_text(errors="replace")
        except (OSError, PermissionError):
            continue
        names = []
        for m in re.finditer(r"^\s*-?\s*path:\s*[\"']?([A-Za-z0-9_./-]+)", text, re.M):
            n = m.group(1).strip()
            if n and n not in names and n not in ("api", "playback"):
                names.append(n)
        if names:
            return names, str(path)
    return [], ""


# ── Govee ────────────────────────────────────────────────────────────────

def govee_api_key(explicit=None):
    """API key from an argument, the environment, or the first readable file."""
    if explicit:
        return explicit
    env = os.environ.get("GOVEE_API_KEY")
    if env:
        return env.strip()
    for p in GOVEE_KEY_PATHS:
        try:
            text = p.read_text(errors="replace")
        except (OSError, PermissionError):
            continue
        m = re.search(r"^\s*GOVEE_API_KEY\s*=\s*[\"']?([^\"'\s#]+)", text, re.M)
        if m:
            return m.group(1)
    return ""


def govee_cloud_devices(key):
    """Device names, MACs and SKUs from the Govee Platform API.

    The HTTP status is usually 200; the real status is `code` in the envelope.
    """
    req = urllib.request.Request(
        GOVEE_API + "/user/devices",
        headers={"Govee-API-Key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        body = json.loads(r.read().decode())
    if body.get("code") != 200:
        raise RuntimeError("Govee API returned code=%s message=%s"
                           % (body.get("code"), body.get("message")))
    out = []
    for d in body.get("data") or []:
        caps = d.get("capabilities") or []
        out.append({
            "sku": d.get("sku", ""),
            "mac": norm_mac(d.get("device", "")),
            "name": (d.get("deviceName") or "").strip(),
            # Groups appear in the same list with no capabilities.
            "is_group": not caps,
        })
    return out


def _govee_reply_socket():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", GOVEE_REPLY_PORT))
    return s


def govee_lan_multicast(timeout=6.0):
    """Proper discovery. Needs multicast egress, which this network blocks."""
    s = _govee_reply_socket()
    found = {}
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                     socket.inet_aton(GOVEE_MCAST) + socket.inet_aton("0.0.0.0"))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.sendto(json.dumps({"msg": {"cmd": "scan",
                                     "data": {"account_topic": "reserve"}}}).encode(),
                 (GOVEE_MCAST, GOVEE_SCAN_PORT))
        s.settimeout(1.0)
        end = time.time() + timeout
        while time.time() < end:
            try:
                raw, addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            try:
                d = (json.loads(raw.decode("utf-8", "replace")).get("msg") or {}).get("data") or {}
            except json.JSONDecodeError:
                continue
            if d.get("sku"):
                found[d.get("ip") or addr[0]] = {
                    "ip": d.get("ip") or addr[0],
                    "mac": norm_mac(d.get("device", "")),
                    "sku": d.get("sku", ""),
                }
    finally:
        s.close()
    return list(found.values())


def govee_lan_unicast(candidates, timeout=0.4):
    """Fallback that works when multicast is blocked.

    Sends a devStatus READ to each candidate on 4003. A Govee device answers
    with its status packet, which identifies it without changing anything.
    """
    s = _govee_reply_socket()
    out = {}
    try:
        s.settimeout(timeout)
        for ip in candidates:
            try:
                s.sendto(json.dumps({"msg": {"cmd": "devStatus", "data": {}}}).encode(),
                         (ip, GOVEE_CTRL_PORT))
            except OSError:
                continue
            end = time.time() + timeout
            while time.time() < end:
                try:
                    raw, addr = s.recvfrom(4096)
                except socket.timeout:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8", "replace")).get("msg") or {}
                except json.JSONDecodeError:
                    continue
                if msg.get("cmd") in ("devStatus", "scan"):
                    d = msg.get("data") or {}
                    out[addr[0]] = {
                        "ip": addr[0],
                        "mac": norm_mac(d.get("device", "")),
                        "sku": d.get("sku", ""),
                    }
    finally:
        s.close()
    return list(out.values())


def govee_join(cloud, lan):
    """Join cloud names to LAN addresses on MAC. Reports both sides' orphans."""
    by_mac = {d["mac"]: d for d in cloud if d["mac"]}
    rows, lan_macs = [], set()

    for l in lan:
        lan_macs.add(l["mac"])
        c = by_mac.get(l["mac"])
        rows.append({
            "ip": l["ip"], "mac": l["mac"],
            "sku": (c or {}).get("sku") or l.get("sku", ""),
            "name": (c or {}).get("name", ""),
            "matched": bool(c),
        })

    # Cloud devices that never answered on the LAN — offline, or LAN Control off.
    for c in cloud:
        if c["mac"] and c["mac"] not in lan_macs:
            rows.append({
                "ip": "", "mac": c["mac"], "sku": c["sku"],
                "name": c["name"], "matched": False,
            })
    return rows


# ── LAN ──────────────────────────────────────────────────────────────────

def lan_neighbours():
    """IP and MAC for every host the kernel knows about."""
    out = ""
    for cmd in (["ip", "neigh"], ["/usr/sbin/arp", "-a"], ["arp", "-a"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True).stdout
        except OSError:
            continue
        if out.strip():
            break
    hosts = {}
    for line in out.splitlines():
        m = re.match(r"^(\S+) \(([\d.]+)\) at ([0-9a-f:]+)", line)   # macOS arp
        if m:
            name, ip, mac = m.groups()
            if not ip.startswith(("224.", "239.")) and not ip.endswith(".255"):
                hosts[ip] = {"mac": mac, "name": "" if name.startswith("?") else name}
            continue
        parts = line.split()                                          # ip neigh
        if len(parts) >= 5 and parts[0].count(".") == 3:
            ip, mac = parts[0], parts[4]
            if mac != "FAILED" and not ip.startswith(("224.", "239.")):
                hosts[ip] = {"mac": mac, "name": ""}
    return hosts


def port_open(ip, port, timeout=0.6):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((ip, port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def classify(ip):
    return [label for port, label in FINGERPRINTS.items() if port_open(ip, port)]


# ── Home Assistant ───────────────────────────────────────────────────────

def ha_entities(url, token):
    req = urllib.request.Request(
        url.rstrip("/") + "/api/states",
        headers={"Authorization": "Bearer %s" % token,
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


# ── worksheet ────────────────────────────────────────────────────────────

def build_worksheet(ha_url=None, ha_token=None, probe=SONOS_PROBE,
                    govee_key=None, skip_govee=False):
    devices, gaps = [], []

    # --- Sonos ---
    try:
        zones = sonos_zones(probe)
    except Exception as exc:                                          # noqa: BLE001
        zones = []
        gaps.append("Sonos unreachable (%s)" % exc)

    seen = {}
    for z in zones:
        seen.setdefault(z["name"], []).append(z)
    for name, group in seen.items():
        dup = len(group) > 1
        for i, z in enumerate(group):
            canonical = name
            if dup:
                canonical = "%s %s" % (name, "Left" if i == 0 else "Right")
            if z["invisible"]:
                canonical = ""
            devices.append({
                "current": name + (" (duplicate)" if dup else ""),
                "canonical": canonical,
                "area": name if not z["invisible"] else "",
                "class": "Speaker",
                "labels": [],
                "rename_at": "sonos",
                "note": "bonded component, not a room" if z["invisible"] else
                        ("duplicate zone name" if dup else ""),
                "address": z["ip"],
            })

    # --- camera streams ---
    streams, src = mediamtx_streams()
    if streams:
        for s in streams:
            base = re.sub(r"^tapo-", "", s).split("/")[-1]
            devices.append({
                "current": s,
                "canonical": "%s Camera" % base.replace("-", " ").title(),
                "area": base.replace("-", " ").title(),
                "class": "Camera",
                "labels": ["outdoor"] if base in ("alley", "driveway", "courtyard") else [],
                "rename_at": "homeassistant",
                "note": "stream path from %s" % src,
                "address": "",
            })
    else:
        gaps.append("no mediamtx config readable - camera names unknown")

    # --- LAN fingerprint ---
    hosts = lan_neighbours()
    udp_only = []
    if hosts:
        for ip in hosts:
            if any(d.get("address") == ip for d in devices):
                continue
            kinds = classify(ip)
            if kinds:
                for k in kinds:
                    devices.append({
                        "current": "unknown @ %s" % ip,
                        "canonical": "", "area": "",
                        "class": k.split(" (")[0],
                        "labels": [], "rename_at": "homeassistant",
                        "note": "fingerprinted by open port", "address": ip,
                    })
            else:
                udp_only.append(ip)
    else:
        gaps.append("could not read the neighbour table - run a ping sweep first")

    # --- Govee ---
    if not skip_govee:
        key = govee_api_key(govee_key)
        cloud, lan = [], []

        if key:
            try:
                cloud = govee_cloud_devices(key)
            except Exception as exc:                                  # noqa: BLE001
                gaps.append("Govee cloud query failed (%s)" % exc)
        else:
            gaps.append("no Govee API key found - checked GOVEE_API_KEY and %s"
                        % ", ".join(str(p) for p in GOVEE_KEY_PATHS))

        try:
            lan = govee_lan_multicast()
        except OSError:
            lan = []
        if not lan:
            # Multicast is blocked on this network; probe the UDP-only hosts.
            try:
                lan = govee_lan_unicast(udp_only) if udp_only else []
            except OSError:
                lan = []
        if not lan:
            gaps.append("no Govee device answered on the LAN - LAN Control is "
                        "off, or multicast is blocked and no UDP-only host "
                        "answered a devStatus probe")

        if cloud or lan:
            known_areas = [d["area"] for d in devices if d["area"]]
            for row in govee_join(cloud, lan):
                if not row["matched"] and not row["ip"]:
                    note = "in the Govee app but never answered on the LAN"
                elif row["matched"]:
                    note = "cloud name joined to LAN address on MAC"
                else:
                    note = "on the LAN but not in the Govee app list"
                devices.append({
                    "current": row["name"] or ("unknown @ %s" % row["ip"]),
                    "canonical": "",
                    "area": infer_area(row["name"], known_areas),
                    "class": "Light",
                    "labels": [],
                    "rename_at": "homeassistant",
                    "note": note,
                    "address": row["ip"],
                })
            # Govee lights are not TCP-reachable, so remove them from the
            # "unidentified UDP-only host" gap line if they now have a name.
            named = {r["ip"] for r in govee_join(cloud, lan) if r["ip"]}
            udp_only = [ip for ip in udp_only if ip not in named]

    if udp_only:
        gaps.append("%d host(s) with no open TCP port: %s"
                    % (len(udp_only), ", ".join(sorted(udp_only))))

    # --- Home Assistant ---
    if ha_url and ha_token:
        try:
            for st in ha_entities(ha_url, ha_token):
                eid = st.get("entity_id", "")
                if not eid or eid.split(".")[0] in ("person", "zone", "sun", "update"):
                    continue
                devices.append({
                    "current": st.get("attributes", {}).get("friendly_name", eid),
                    "canonical": "", "area": "",
                    "class": eid.split(".")[0].title(),
                    "labels": [], "rename_at": "homeassistant",
                    "note": "entity %s" % eid, "address": "",
                })
        except Exception as exc:                                      # noqa: BLE001
            gaps.append("Home Assistant query failed (%s)" % exc)
    else:
        gaps.append("no Home Assistant URL and token given - the authority is "
                    "not in this list yet")

    return devices, gaps


def emit_yaml(devices, gaps, stream=sys.stdout):
    areas = sorted({d["area"] for d in devices if d["area"]})
    stream.write("# naming-worksheet.yml — generated by inventory.py\n")
    stream.write("# Fill in every blank 'canonical' and 'area', then apply.\n")
    stream.write("# Fill canonical names as <area>_<device> (e.g. kitchen_lamp).\n\n")
    stream.write("areas:\n")
    for a in areas:
        stream.write("  - %s\n" % a)
    if not areas:
        stream.write("  []\n")
    stream.write("\ndevices:\n")
    for d in devices:
        stream.write("  - current: %s\n" % json.dumps(d["current"]))
        stream.write("    canonical: %s\n" % json.dumps(d["canonical"]))
        stream.write("    area: %s\n" % json.dumps(d["area"]))
        stream.write("    class: %s\n" % d["class"])
        stream.write("    labels: [%s]\n" % ", ".join(d["labels"]))
        stream.write("    rename_at: %s\n" % d["rename_at"])
        if d.get("address"):
            stream.write("    address: %s\n" % d["address"])
        if d.get("note"):
            stream.write("    note: %s\n" % json.dumps(d["note"]))
    stream.write("\n# --- gaps in this inventory ---\n")
    for g in gaps or ["none"]:
        stream.write("#   %s\n" % g)


# ── cli ──────────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("sonos")
    sp.add_argument("--probe", default=SONOS_PROBE)

    sub.add_parser("streams")

    sg = sub.add_parser("govee", help="cloud names joined to LAN addresses")
    sg.add_argument("--key", help="API key (otherwise env or config file)")
    sg.add_argument("--json", action="store_true")

    sh = sub.add_parser("ha")
    sh.add_argument("--url", required=True)
    sh.add_argument("--token", required=True)

    sw = sub.add_parser("worksheet")
    sw.add_argument("--ha-url")
    sw.add_argument("--ha-token")
    sw.add_argument("--probe", default=SONOS_PROBE)
    sw.add_argument("--govee-key")
    sw.add_argument("--skip-govee", action="store_true")
    sw.add_argument("--out")

    args = ap.parse_args(argv)

    if args.cmd == "sonos":
        try:
            zones = sonos_zones(args.probe)
        except Exception as exc:                                      # noqa: BLE001
            print("Sonos unreachable: %s" % exc, file=sys.stderr)
            return 1
        names = {}
        for z in zones:
            names.setdefault(z["name"], []).append(z)
        for z in zones:
            flag = "  <-- DUPLICATE" if len(names[z["name"]]) > 1 else ""
            inv = "  (bonded component)" if z["invisible"] else ""
            print("%-12s %-16s %-14s%s%s" % (z["name"], z["ip"], z["uuid"][:14], inv, flag))
        dupes = [n for n, g in names.items() if len(g) > 1]
        if dupes:
            print("\nduplicate zone names: %s" % ", ".join(dupes))
        return 0

    if args.cmd == "streams":
        names, src = mediamtx_streams()
        if not names:
            print("no mediamtx config readable at any of: %s"
                  % ", ".join(MEDIAMTX_PATHS), file=sys.stderr)
            return 1
        print("source: %s" % src)
        for n in names:
            print("  %s" % n)
        return 0

    if args.cmd == "govee":
        key = govee_api_key(args.key)
        if not key:
            print("no Govee API key. Set GOVEE_API_KEY, or put it in one of:",
                  file=sys.stderr)
            for p in GOVEE_KEY_PATHS:
                print("  %s" % p, file=sys.stderr)
            print("\nGet one: Govee Home app > Profile > Settings > "
                  "Apply for API Key", file=sys.stderr)
            return 2

        cloud = []
        try:
            cloud = govee_cloud_devices(key)
            print("cloud: %d device(s), %d group(s)"
                  % (sum(1 for d in cloud if not d["is_group"]),
                     sum(1 for d in cloud if d["is_group"])))
        except Exception as exc:                                      # noqa: BLE001
            print("cloud query failed: %s" % exc, file=sys.stderr)

        try:
            lan = govee_lan_multicast()
        except OSError:
            lan = []
        mode = "multicast"
        if not lan:
            hosts = lan_neighbours()
            cands = [ip for ip in hosts if not classify(ip)]
            lan = govee_lan_unicast(cands) if cands else []
            mode = "unicast fallback (%d candidate host(s))" % len(cands)

        rows = govee_join(cloud, lan)
        if args.json:
            print(json.dumps(rows, indent=2))
            return 0

        print("lan:   %d device(s) via %s" % (len(lan), mode))
        print()
        print("%-16s %-26s %-10s %-24s %s" % ("IP", "MAC", "SKU", "NAME", "MATCH"))
        for r in rows:
            print("%-16s %-26s %-10s %-24s %s"
                  % (r["ip"] or "-", r["mac"] or "-", r["sku"] or "-",
                     (r["name"] or "-")[:24], "yes" if r["matched"] else "no"))
        unmatched_cloud = [r for r in rows if not r["matched"] and not r["ip"]]
        if unmatched_cloud:
            print("\n%d device(s) in the Govee app never answered on the LAN."
                  % len(unmatched_cloud))
            print("Turn on LAN Control for each, in the Govee Home app.")
        return 0

    if args.cmd == "ha":
        try:
            states = ha_entities(args.url, args.token)
        except Exception as exc:                                      # noqa: BLE001
            print("Home Assistant query failed: %s" % exc, file=sys.stderr)
            return 1
        for st in sorted(states, key=lambda s: s.get("entity_id", "")):
            print("%-45s %s" % (st.get("entity_id"),
                                st.get("attributes", {}).get("friendly_name", "")))
        return 0

    devices, gaps = build_worksheet(
        args.ha_url, args.ha_token, args.probe, args.govee_key, args.skip_govee)
    if args.out:
        with open(args.out, "w") as fh:
            emit_yaml(devices, gaps, fh)
        print("wrote %s (%d devices)" % (args.out, len(devices)))
        for g in gaps:
            print("  gap: %s" % g)
    else:
        emit_yaml(devices, gaps)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
