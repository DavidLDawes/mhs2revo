# mhs2revo

[![tests](https://github.com/DavidLDawes/mhs2revo/actions/workflows/test.yml/badge.svg)](https://github.com/DavidLDawes/mhs2revo/actions/workflows/test.yml)

An MHS-style MCP server for a Revopoint 3D camera (target: POP 2), in the same style
as [mhs2core](https://github.com/DavidLDawes/mhs2core) for grblHAL. It reaches the
camera through **revo-bridge**, a small C++ helper built in the
[3DViewer fork](https://github.com/DavidLDawes/3DViewer) (`src/csbridge/`) on
Revopoint's SDK.

**Status:** the camera side works end to end against a fake camera, and against the
real revo-bridge with no camera attached. **It has not been run with a real camera
yet.** The turntable and merging views into one object are not built yet. See
[`PLAN.md`](PLAN.md).

```
AI agent --MCP stdio--> mhs2revo (Python) --JSON lines--> revo-bridge (C++) --SDK--> camera
```

## Build and test locally

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -v                          # unit tests, no camera or bridge needed
python scripts/smoke_test.py fake  # end to end over MCP stdio, against a fake bridge
```

Using a real camera also needs revo-bridge, built from the 3DViewer fork (see Setup below).

## CI

GitHub Actions ([`.github/workflows/test.yml`](.github/workflows/test.yml)) runs on every
push to `main`, every pull request, and on demand. A matrix runs the same job on Ubuntu
with Python 3.10 and 3.12 and on Windows with Python 3.12, with fail-fast off so one
failure doesn't hide the others. Each run installs the package, runs the unit and
fake-bridge tests with pytest, then runs `scripts/smoke_test.py fake`, which drives the
server the way a real MCP client does, over stdio. Nothing in CI needs the camera, the
Revopoint SDK or revo-bridge.

## What it exposes

Resources (`{id}` is `MHS_DEVICE_ID`, default `revo1`):

| URI | What |
|-----|------|
| `device://{id}/info` | bridge/SDK versions; the connected camera (model, serial, firmware, calibration), or the attached cameras |
| `device://{id}/cameras` | cameras visible now, and whether another program holds each one |
| `device://{id}/capabilities` | stream formats and resolutions, every property with its range, which properties are untested, capture outputs, turntable, plus a generated `description` |
| `device://{id}/settings`, `.../settings/{name}` | current property values (and those the camera refused to report) |
| `device://{id}/state` | bridge running or restarting, connected, streaming, control claimed, last error, recent events. **Subscribable** |
| `device://{id}/errors` | what each error code means |
| `device://{id}/scans`, `.../scans/{scan_id}` | scans and their manifests: per view, the files, calibration, settings snapshot, turntable angle |
| `device://{id}/scans/{scan_id}/files/{name}` | a file's host path, size, sha256, and for a PLY its point count and bounding box |
| `.../files/{name}/content` | the file's bytes, up to `MHS_INLINE_MAX_BYTES` |

Tools: `acquire_control` / `release_control`, `connect_camera`, `disconnect_camera`,
`set_property`, `start_stream`, `stop_stream`, `capture`, `new_scan`, `delete_scan`
(confirm=True), and `restart_camera`. The tools that change the camera or the scans
require the ownership claim; **stopping (`stop_stream`, `disconnect_camera`) never
does**.

## Setup

1. Build revo-bridge in the 3DViewer fork (see its README). On Windows it ends up at
   `3DViewer\build\bin\revo-bridge.exe` and needs Qt's `bin` directory on its PATH.
2. Install this package:

   ```
   python -m venv .venv
   .venv\Scripts\pip install -e ".[dev]"
   ```

## Running

```
set MHS_REVO_BRIDGE=C:\...\3DViewer\build\bin\revo-bridge.exe
set MHS_REVO_BRIDGE_PATH=C:\Qt\5.15.2\msvc2019_64\bin
set MHS_SCAN_DIR=C:\scans
.venv\Scripts\mhs2revo
```

With `MHS_REVO_BRIDGE=fake`, the built-in fake camera is used instead. It's useful for
trying the MCP surface with no hardware, and everything the server reports is then
marked SIMULATED.

`MHS_DEVICE_ID` (default `revo1`; on this bench `3d-camera`) must be lowercase letters, digits and `-`, the same rule as mhs2core, since ids appear in `device://<id>/...` URIs. The server refuses to start otherwise.

Other settings: `MHS_CAMERA_SERIAL` (if several cameras are attached),
`MHS_AUTO_CONNECT` (default on), `MHS_CLAIM_TIMEOUT_S`, `MHS_INLINE_MAX_BYTES`,
`MHS_REVO_BRIDGE_ARGS`, `MHS_LOG_LEVEL`. They're documented at the top of
`mhs2revo/server.py`.

Only one program can hold the camera at a time: close 3DViewer or Revo Scan first.

## Tests

- `pytest`: unit tests plus end-to-end tests through an in-memory MCP session and the
  fake bridge, run as a real subprocess. No hardware needed.
- `python scripts/smoke_test.py fake`: the server as a stdio MCP subprocess, driven like
  a real client.
- `python scripts/smoke_test.py <revo-bridge path> --bridge-path <Qt bin>`: the same
  against the real bridge. With no camera attached it checks startup and discovery. With
  a camera it also streams, captures one view with every output, checks the PLY, and
  stops.

CI runs the first two on Linux and Windows. A pass there says nothing about a real
camera.

## Related repos

Part of the [Controller](https://github.com/DavidLDawes/Controller) project:
`mhs2core` (grblHAL MCP server), `core` / `RP2040` (grblHAL firmware), and `3DViewer`
(the Revopoint viewer fork, the SDK, and revo-bridge).

## License

See [LICENSE.md](LICENSE.md).
