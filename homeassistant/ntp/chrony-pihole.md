# Offline Camera NTP Lock (`chrony` + Pi-hole)

Goal: Serve authoritative LAN NTP from `home-hub` (`192.0.2.10`) before
dropping WAN egress for the 4 Tapo cameras. Never block camera WAN access
until the 24-hour NTP soak is green, or clip timestamps will drift.

## 1. Install `chrony` and Disable `systemd-timesyncd`

Run on `home-hub`:

```bash
sudo apt update
sudo apt install -y chrony
sudo systemctl disable --now systemd-timesyncd
sudo systemctl enable --now chrony
```

## 2. Configure `/etc/chrony/conf.d/local-lan.conf`

Write `/etc/chrony/conf.d/local-lan.conf` so `home-hub` answers UDP `123`
for the local subnet and stays authoritative even if WAN drops:

```bash
sudo tee /etc/chrony/conf.d/local-lan.conf << 'EOF'
allow 192.0.2.0/24
local stratum 10
EOF
sudo systemctl restart chrony
```

Check `nftables` permits UDP `123` from `192.0.2.0/24` on `home-hub` if
blocked by the default-drop input policy.

## 3. Add Pi-hole Local DNS Override

Tapo cameras hardcode `time.windows.com` for NTP. In Pi-hole
(`http://192.0.2.10:8080/admin` -> Local DNS -> DNS Records), add:

| Domain | IP Address |
|---|---|
| `time.windows.com` | `192.0.2.10` |

Verify resolution from the LAN:

```bash
dig +short time.windows.com @192.0.2.10
```

Expected output: `192.0.2.10`.

## 4. 24-Hour Soak Verification (Mandatory Gate)

Verify UDP `123` sync immediately, then re-verify after 24 hours:

```bash
ntpdate -q 192.0.2.10
sudo chronyc tracking
sudo chronyc clients
```

Confirm:
- `ntpdate -q 192.0.2.10` returns a stratum `<= 10` offset without timeout.
- `sudo chronyc clients` shows recent NTP requests from the 4 Tapo IPs
  (`192.0.2.11`, `192.0.2.12`, `192.0.2.13`, `192.0.2.14`) with `0` drop
  errors over 24 hours.

## 5. Drop Camera WAN Egress (Only After 24h Green Soak)

Only after `chronyc clients` is clean for 24 hours, add a router firewall rule
dropping outbound WAN traffic for the 4 Tapo cameras (LAN access to
`192.0.2.10` stays open):

| Camera | IP | Action |
|---|---|---|
| `tapo-kitchen` | `192.0.2.11` | Drop WAN egress |
| `tapo-alley` | `192.0.2.12` | Drop WAN egress |
| `tapo-driveway` | `192.0.2.13` | Drop WAN egress |
| `tapo-courtyard` | `192.0.2.14` | Drop WAN egress |

This blocks cloud telemetry and forced firmware updates while preserving local
RTSP/ONVIF (`vigil-mediamtx` -> Frigate) and local NTP timestamps.
