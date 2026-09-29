# mhs2revo

MHS-style MCP server for a Revopoint 3D scanner and turntable, built on the
[Revopoint 3DViewer](https://github.com/DavidLDawes/3DViewer) SDK.

**Status: planning. There is no code yet.** See [`PLAN.md`](PLAN.md) for what the camera
SDK offers, the proposed architecture, and the phased plan.

## What it will do

It will expose a Revopoint binocular structured-light camera (and a turntable) to AI
agents over MCP (stdio), the same way [mhs2core](https://github.com/DavidLDawes/mhs2core)
exposes a grblHAL motion controller:

- **Discovery**: camera model, serial, firmware, supported streams and resolutions,
  every property with its range, lamp/laser controls, and turntable if configured.
- **Input**: current settings, live state (connected / streaming / scanning), CPU
  temperature, errors.
- **Control**: set properties, lamps and laser, software trigger, capture, and rotate
  the turntable. All of these are gated behind an ownership claim, and stopping is never
  gated.
- **Monitoring and results**: capture and scan jobs with progress, and per-scan manifests
  with the result files (depth, IR, RGB, PLY point clouds, and optionally a merged mesh).

## Architecture (proposed)

```
AI agent --MCP stdio--> mhs2revo (Python) --JSON lines--> revo-bridge (C++, 3DViewer fork) --SDK--> camera
                              \
                               +--> turntable (see PLAN.md item 5)
```

## Related repos

Part of the [Controller](https://github.com/DavidLDawes/Controller) project:
`mhs2core` (grblHAL MCP server), `core` / `RP2040` (grblHAL firmware), and `3DViewer`
(the Revopoint viewer fork and the SDK).

## License

See [LICENSE.md](LICENSE.md).
