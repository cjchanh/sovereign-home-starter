# Nomen Proxy & Lint Adapter (`Nomen -> gate/actuator_gate.py -> HA`)

This folder is a **thin configuration, lockfile, and stdio adapter** — NOT a copy
of `nomen` or `nomen-lint`. It invokes installed `nomen` and `nomen-lint`
binaries directly in front of `gate/actuator_gate.py`.

## Chain of Control

```text
Agent -> nomen serve (home-proxy.config.json + home-tools.lock.json)
      -> nomen/gate_mcp_bridge.py (stdio, 0 HA tokens)
      -> gate/actuator_gate.py (127.0.0.1:8124, Bearer auth + fail-closed policy)
      -> Home Assistant (127.0.0.1:8123)
```

## Files

- `home-manifest.json`: `nomen_lint.py all` manifest verifying `enum_parity`
  (`allowed_options` across `gate/policy.json` and `homeassistant/mcp/tool_policy.json`)
  and `count_claims`.
- `gate_mcp_bridge.py`: Minimal stdio MCP server exposing 5 canonical safe tools
  (`home.climate.set`, `home.light.set`, `home.media.set`, `home.mode.set`,
  `home.printer.get`) and forwarding calls to `127.0.0.1:8124/evaluate`.
- `home-proxy.config.json`: `nomen serve --config` proxy config with receipt logging.
- `home-tools.lock.json`: Nomen `LockFile` (`schema_version: 1`) pinning exact
  SHA-256 `definition_hash` and `binary_hash` values for every tool row.

## Verify & Operator Sign

Run `nomen-lint`:

```bash
python3 /path/to/nomen-lint/nomen_lint.py all --config nomen/home-manifest.json
```

Sign `home-tools.lock.json` with your operator Ed25519 key (replacing the
zero-byte placeholder in `operator_signature`), then verify with:

```bash
nomen lock verify --lock nomen/home-tools.lock.json --trust operator-ed25519-primary=<PUBKEY_HEX>
```
