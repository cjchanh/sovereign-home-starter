# MediaMTX Single-Producer `stream2` Addition (`home-hub`)

Tapo 2K cameras drop streams past `2` concurrent RTSP connections. Keep
`vigil-mediamtx` as the sole RTSP reader for all `4` cameras and expose both
`stream1` (`_main`, 2K record) and `stream2` (`_sub`, 360p/480p detect) on
loopback `127.0.0.1:18554`.

## Paths to add to `mediamtx.yml.template`

Keep existing `tapo-{kitchen,alley,driveway,courtyard}` paths (or alias them to
`_main`) and add `_main` + `_sub` entries using the existing env placeholders
`${VIGIL_RTSP_USER}` and `${VIGIL_RTSP_PASS}` (never hardcode credentials):

```yaml
  tapo-kitchen_main:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.11:554/stream1
    sourceOnDemand: true
    record: false
  tapo-kitchen_sub:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.11:554/stream2
    sourceOnDemand: true
    record: false

  tapo-alley_main:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.12:554/stream1
    sourceOnDemand: true
    record: false
  tapo-alley_sub:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.12:554/stream2
    sourceOnDemand: true
    record: false

  tapo-driveway_main:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.13:554/stream1
    sourceOnDemand: true
    record: false
  tapo-driveway_sub:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.13:554/stream2
    sourceOnDemand: true
    record: false

  tapo-courtyard_main:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.14:554/stream1
    sourceOnDemand: true
    record: false
  tapo-courtyard_sub:
    source: rtsp://${VIGIL_RTSP_USER}:${VIGIL_RTSP_PASS}@192.0.2.14:554/stream2
    sourceOnDemand: true
    record: false
```

## Verify single-producer invariant after Frigate starts

Only the `mediamtx` PID should hold TCP `:554` sockets to the 4 cameras:

```bash
ss -tnp | rg ':554'
curl -s http://127.0.0.1:9997/v3/paths/list | jq '.items[].name'
```
