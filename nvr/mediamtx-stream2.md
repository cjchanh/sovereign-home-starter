# MediaMTX Single-Producer `stream2` Addition (`home-hub`)

Tapo 2K cameras drop streams past `2` concurrent RTSP connections. Keep
`vigil-mediamtx` as the sole RTSP reader for all `4` cameras on explicit
loopback `rtspAddress: 127.0.0.1:8554` (Home Assistant's embedded `go2rtc` uses `127.0.0.1:18554`).

## Critical Single-Producer Rule (Keep <= 2 Streams per Camera)

**Do NOT add `_main` paths alongside the `4` existing `tapo-*` paths.**
Adding `_main` plus `_sub` while keeping `tapo-*` opens `3` upstream sessions
per camera and exceeds Tapo's `2`-stream hardware limit.

Instead:
1. Pin `rtspAddress: 127.0.0.1:8554` explicitly in `mediamtx.yml.template`.
2. Keep the `4` existing `tapo-{kitchen,alley,driveway,courtyard}` paths as the
   sole `stream1` (2K record) sources.
3. Add **only** the `4` `tapo-*_sub` (`stream2`, 360p/480p detect) paths below.
4. Keep Tapo paths restricted to loopback `127.0.0.1` / `::1` readers (scope
   non-loopback `user: any` away from Tapo paths).
5. Use distinct per-camera env vars (`${VIGIL_RTSP_PASS_KITCHEN}`, etc.) if you
   rotate cameras to distinct passwords, then render to `/run/vigil/mediamtx.yml`
   with `mediamtx/render_config.sh`.

## Paths to add to `mediamtx.yml.template`

```yaml
rtspAddress: 127.0.0.1:8554
```

Append only the `4` `_sub` paths beside existing `tapo-{kitchen,alley,driveway,courtyard}`:

```yaml
  tapo-kitchen_sub:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.11:554/stream2
    rtspTransport: tcp
    sourceOnDemand: true
    record: false

  tapo-alley_sub:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.12:554/stream2
    rtspTransport: tcp
    sourceOnDemand: true
    record: false

  tapo-driveway_sub:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.13:554/stream2
    rtspTransport: tcp
    sourceOnDemand: true
    record: false

  tapo-courtyard_sub:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.14:554/stream2
    rtspTransport: tcp
    sourceOnDemand: true
    record: false
```

## Verify single-producer invariant and all `8` feeds after Frigate starts

Only the `mediamtx` PID should hold TCP `:554` sockets to the `4` cameras, and
all `8` Tapo paths (`4` main + `4` `_sub`) must report `ready: true`:

```bash
ss -tnp | grep ':554'
curl -s http://127.0.0.1:9997/v3/paths/list | grep -E 'tapo-|ready'
```
