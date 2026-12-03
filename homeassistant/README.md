# Home Assistant Container Stack (Renter-Safe Template)

Local-first Home Assistant container configuration designed to run behind a
Tailscale-only reverse proxy (`home.arpa`) with loopback safety gating.

- **Packages:** `homeassistant/packages/` (`house_mode`, `adaptive_lighting`,
  `camera_self_heal`, `bambu_p2s`, `recovery_mode`, `quick_reminders`, `quick_restock`).
- **Safety policy:** `homeassistant/mcp/tool_policy.json` (enum-checked against
  `gate/policy.json` via `nomen/home-manifest.json`).
- **Example host network:** Replace RFC 5737 example addresses (`192.0.2.x`) and
  `person.owner` with your own LAN values in your private deployment overlay.
