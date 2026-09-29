# mhs2revo: status and plan

`mhs2revo` will be an MHS-style MCP server for a Revopoint 3D scanner (binocular
infrared structured-light camera; the target is a **POP 2**), with turntable-driven multi-view
scans. It follows `../mhs2core` in shape: stdio MCP, discovery / input / control /
monitoring, safety gating, and honest scope (see `../mhs2core/MHS-PROPOSAL.md`).

This plan comes from reading the code only. **No camera or turntable has been available
yet**, so everything below about device behavior comes from the SDK headers and 3DViewer's
use of them. None of it has been checked on hardware.

## Status

| # | Item | State |
|---|------|-------|
| 0 | 3DViewer fork builds (Win/Linux), hardware-free tests, CI | Done 2026-09-28 (see `../3DViewer/CLAUDE.md`) |
| 1 | `revo-bridge`: C++ helper over the SDK, JSON lines on stdio | **Built, not yet run on a camera** (2026-09-28; 3DViewer PR #2) |
| 2 | mhs2revo skeleton: package, `BridgeLink` transport, fake bridge, CI | Planned |
| 3 | Discovery + input + camera control resources/tools | Planned |
| 4 | Captures as jobs; result files and their manifest | Planned |
| 5 | Turntable | **Open**: which turntable is still being checked (Q2). Work that doesn't depend on it goes ahead. |
| 6 | Turntable scan job (N views, rotate, capture) | Planned, after 4 + 5 |
| 7 | Multi-view merge to a single 3D object (optional extra) | Planned, experimental |
| 8 | Hardware verification scripts, on the bench | Needs the camera |

## What the source review found

Sources: `../3DViewer` (fork of Revopoint/3DViewer 1.2.17) and its bundled closed-source
SDK, `thirdparty/3DCamera` v3.2.23 (Windows x64, Linux x64, macOS x86_64).

### a) Features we can report (discovery)

Everything is discoverable from the SDK at runtime; nothing needs hard-coding per model:

- **Enumeration / identity**: `ISystem::queryCameras()` -> `CameraInfo` (`name`, `serial`,
  `uniqueId`, `firmwareVersion`, `algorithmVersion`); `getCameraTypeBySN()` ->
  `CameraType` (HD, SURFACE, SENSE_PRO, POP_1/2/3, MINI(+no-RGB), RANGE, TRACER_P1/P2);
  `getSdkVersion()`; connection status (`CS_IDLE`, `CS_CONNECTED_BY_SDK`,
  `CS_CONNECTED_BY_OTHER`); USB vs network connection.
- **Streams**: `isStreamSupport(DEPTH|RGB)` and `getStreamInfos()` -> the list of
  (format, width, height, fps). Depth formats include `Z16`, `Z16Y8Y8` (depth + left/right
  IR images), `PAIR` (raw left/right IR, the binocular pair), `XZ32`, `GRAY`. RGB is
  `MJPG`/`RGB8`.
- **Properties with ranges**: `getPropertyRange()` for gain, exposure, frame time, auto
  exposure, white balance, focus (the `PROPERTY_TYPE` enum); extension properties
  (`PROPERTY_TYPE_EXTENSION`) for depth range, depth scale, ROI, HDR mode/settings, trigger
  mode, fringe pattern, fast scan mode, multi-frame fusion, background threshold, RGB
  exposure time range, **CPU temperature**, gyro support.
- **Calibration**: depth/RGB intrinsics, extrinsics, distortion. These are needed to turn
  depth into points and to texture them.

3DViewer's own parameter list (`src/cscamera/include/cameraparaid.h`) is the curated
subset it exposes in the GUI. It is a good default for "settings".

### b) How we control it

- Connect / disconnect / `restart()`; start / stop / pause / resume a stream at a chosen
  `StreamInfo`.
- **Triggering**: set `PROPERTY_EXT_TRIGGER_MODE` to `TRIGGER_MODE_SOFTWAER` and call
  `softTrigger()`. Then `getPairedFrame()` (depth + RGB) or `getFrame()`. This is how
  3DViewer's single-shot capture works. Hardware trigger in/out modes also exist.
- Set basic properties (`setProperty`) and extension properties (`setPropertyExtension`),
  e.g. exposure, gain, depth range, HDR.
- **Lamps**: `PROPERTY_EXT_LED_ON_OFF`, `PROPERTY_EXT_LED_CTRL` (`LedCtrlParam`:
  `IR_LED` / `RGB_LED` / `LASER_LED` x steady / blink / enable / disable),
  `PROPERTY_EXT_LASER_ON_OFF`, `PROPERTY_EXT_LASER_BRIGHTNESS`. **3DViewer never calls
  any of these**, so which models honor which ID is unknown until tried on the bench.
- **Not in the SDK: the turntable.** Neither the SDK nor 3DViewer has any turntable,
  motor or rotation control. See item 5.

### c) How we check status

- Hot-plug via `setCameraChangeCallback` (cameras added/removed) and alarms via
  `setCameraAlarmCallback` (a JSON string; its schema isn't documented).
- `ERROR_CODE` on every call (not found, not connected, busy, stream not started, frame
  timeout, not supported, property get/set failed, HID errors). `getCameraErrorString()`
  gives the text.
- CPU temperature (`PROPERTY_EXT_CPU_TEMPRATRUE`). Frame timestamps. Per-frame
  `ExtraInfo` (timestamp, gyro pose on models with an IMU).
- 3DViewer adds its own state machine on top (`CAMERA_STATE` in `cstypes.h`: connecting,
  connected, streaming, paused, restarting, ...). mhs2revo should keep an equivalent.

### d) How we get results

- Raw frames: depth (16-bit, scaled by `PROPERTY_EXT_DEPTH_SCALE` to mm), left/right IR,
  RGB.
- **Point cloud per shot**: header-only `cs::Pointcloud::generatePoints()` (depth +
  intrinsics, optionally RGB intrinsics/extrinsics for texture) then `exportToFile()` ->
  **PLY** (ascii or binary, xyz + normals, optional RGB). This is exactly what 3DViewer
  saves. `PointcloudWithMesh` can also write a single-view mesh PLY; 3DViewer doesn't use it.
- 3DViewer's capture tool saves depth/RGB as PNG (16-bit depth) or raw, plus PLY, and can
  bundle a capture as a `.zip` with `CaptureParameters.yaml` (intrinsics etc.) that
  `FormatConverter` re-exports later.
- **What does not exist**: registration of multiple views into one model, meshing into a
  watertight object, OBJ/STL export. The "3D object file" Revo Scan produces comes from
  Revopoint's closed desktop app, not this SDK. mhs2revo would have to build that itself
  (item 7).

### Other things worth knowing

- The SDK also has a C API (`h/*.h`, exported from the same library: `createSystem`,
  `systemConnectCamera`, `cameraGetFrame`, `cameraSoftwareTrigger`,
  `cameraSetPropertyExtension`, ...). But `PropertyExtension` is a large packed union passed
  **by value**, and `cameraGetFrame` takes a C++ reference. That's workable from `ctypes`
  but fragile. See the transport decision below.
- The SDK has networking and log-server functions (`setSdkEnableNetworking`,
  `setSdkLogServerInfo`, `setEnableNetworking`, `oss*` logging). Whether it makes outbound
  connections is unknown. No packet capture is needed to find out: once `revo-bridge`
  exists, watch that one process's connections with Windows' built-in tools
  (`Get-NetTCPConnection` / `Get-NetUDPEndpoint -OwningProcess <pid>`, or Resource
  Monitor's Network tab) while it enumerates, connects to the POP 2 over USB, and
  captures. Also try `setSdkEnableNetworking(false)` in USB mode and confirm the camera
  still works. Part of item 8.
- USB access needs `scripts/cs_uvc_config.sh` / udev rules on Linux and the RPC helper on
  macOS. Windows needs nothing extra.
- Only one process can hold the camera (`CS_CONNECTED_BY_OTHER`). 3DViewer and mhs2revo
  can't both be connected at once.

## Architecture

```
AI agent (MCP client)
     |  MCP over stdio
     v
mhs2revo (Python, mcp<2)        discovery · input · control · monitoring
     |   ownership, confirmations, file confinement, jobs
     |  JSON lines over a subprocess's stdin/stdout
     v
revo-bridge (C++, built in the 3DViewer fork)
     |  3DCamera SDK (C++ API) + header-only Processing.hpp
     v
Revopoint camera (USB or Wi-Fi)

turntable: see item 5 (not reachable through the SDK)
```

**Decision (recommended): a small C++ helper process rather than `ctypes`.** Reasons:

- The SDK is C++-first. The C API passes a big packed union by value, and getting its
  layout wrong corrupts memory silently. A C++ helper compiles against the real headers,
  so the compiler owns the ABI.
- Point cloud generation and PLY/mesh export are header-only C++ (`Processing.hpp`). The
  helper gets them for free; `ctypes` can't call them.
- It gives the same shape as mhs2core: Python owns MCP and policy, and a line protocol
  crosses a process boundary (serial there, a pipe here). If the SDK crashes or hangs, it
  takes down the helper, not the MCP server, which can restart it (like `GrblLink`'s
  reconnect).
- It keeps the GPL 3DViewer code, the closed SDK binaries, and mhs2revo apart at a process
  boundary. The helper lives in the 3DViewer fork, next to the SDK and CMake it needs
  (`src/csbridge/`, its own target, no GUI dependency). The fork's CI already builds on
  Linux and Windows.

Cost: a second language and build for mhs2revo users. The `ctypes` path stays the fallback
if that turns out to be the bigger problem.

## Plan

### 1. `revo-bridge` (3DViewer fork, `src/csbridge/`)

**Built 2026-09-28** (3DViewer PR #2, stacked on #1). It builds and passes its tests on
Windows and Linux CI. **It hasn't been run against the POP 2 yet.** The protocol and
command reference is in `../3DViewer/src/csbridge/README.md`, which mhs2revo's
`bridge_link.py` codes against. Changes from the original plan for this item:

- Lamps, laser and temperature are **properties** in the `get`/`set` allow-list
  (`led`, `led_ctrl`, `laser.on`, `laser.brightness`, `cpu_temperature`), not separate
  commands. Each property says whether 3DViewer itself uses it (`used_by_3dviewer`). The
  LED, laser and fringe ones don't, so they are the first things to try on the bench.
- `capture` has `fresh` (on by default): it clears the SDK's frame buffer before taking a
  frame, so a capture right after a turntable move doesn't return a frame from before the
  move. Whether that is enough on a POP 2 is a bench check.
- No `mesh` output yet: the SDK's `PointcloudWithMesh` can be added if it turns out useful.
- The bridge requires an absolute `dir` and a plain `name`, but **doesn't confine `dir`**.
  mhs2revo must keep every path under `MHS_SCAN_DIR`.
- Found in the SDK: a textured PLY drops points outside the RGB image (and its first
  row/column), so it can have fewer points than an untextured one. Item 7 should merge
  untextured clouds and color them separately, or accept the loss.

First bench session with the POP 2 (part of item 8): `list`, `connect`, `capabilities`
(record the real stream modes and property ranges here), then `start_stream`,
`capture` with every output in both trigger modes, then the untested properties one at a
time. Also watch the process's network connections during all of this (Q5).

### 2. mhs2revo skeleton

Mirror mhs2core's tooling: `pyproject.toml` (`mcp<2`, Python 3.10+), `mhs2revo/`
package, `pytest`, `.github/workflows/test.yml`, `.gitattributes`, README "Setup /
Running / Tests".

- `bridge_link.py`: the transport. An asyncio subprocess, one request in flight
  (`_cmd_lock`), events routed to callbacks, restart with backoff if the helper dies,
  same "consume your own reply" rule as `GrblLink`. Knows nothing about MCP.
- `tests/fake_bridge.py`: a Python stand-in speaking the same protocol, with a synthetic
  camera (canned capabilities, a generated depth plane, writing a small PLY). It lets the
  whole server run in CI with no SDK and no camera, the same way mhs2core uses a mocked
  transport. It never counts as a hardware pass.
- `ownership.py`: reuse mhs2core's `ControlRegistry` design, copied not imported. There's
  no shared package yet; revisit that once a second copy exists.

### 3. Discovery, input, control (resources and tools)

| MCP | What | From |
|-----|------|------|
| `device://{id}/info` | model, serial, firmware/algorithm version, SDK + bridge version, connection type | `CameraInfo`, `getSdkVersion` |
| `device://{id}/capabilities` | streams + formats/resolutions/fps, each property with range/step/units, lamps/laser (marked "untested" until verified per model), trigger modes, turntable (if configured), result formats offered. Plus a generated plain-language `description`, as in mhs2core | `getStreamInfos`, `getPropertyRange`, `isStreamSupport` |
| `device://{id}/settings` | current values of the curated parameter set | `getProperty` / `getPropertyExtension` |
| `device://{id}/state` | connected / streaming / paused / capturing / scanning, trigger mode, CPU temperature, last error, active job. **Subscribable** (hot-plug + alarm events push updates) | bridge events + polling |
| `device://{id}/errors` | the `ERROR_CODE` catalog with text | `getCameraErrorString` |
| tools `acquire_control` / `release_control` | as mhs2core | - |
| tool `set_property(name, value)` | gated; validated against the discovered range before sending | `setProperty*` |
| tool `set_lamp(led, mode)` / `set_laser(on, brightness?)` | gated; says plainly if the model doesn't support it | LED/laser props |
| tool `start_stream` / `stop_stream` | start gated; **stop never gated** | |
| tool `restart_camera` | gated | `restart()` |

### 4. Captures and results

- `capture(outputs?, texture?, name?)`: gated. Returns a job id quickly; the job does
  trigger -> frame -> files. Files go under `MHS_SCAN_DIR/<scan-id>/` with a
  `manifest.json` (camera serial, settings snapshot, intrinsics/extrinsics, per-view
  files, turntable angle if known, timestamps, errors).
- `device://{id}/scans` (list), `device://{id}/scans/{scan_id}` (manifest + status),
  `device://{id}/jobs/{job_id}` (progress). Long operations report progress via
  `progressToken`, as `run_gcode_program` does.
- **Getting files to the agent**: `device://{id}/scans/{scan_id}/files/{name}` returns
  small files (manifest, previews) inline, and large ones (PLY can be tens of MB) as a path
  + size + sha256 + summary (point count, bounding box) instead of a huge base64 blob.
  Every file path is confined to `MHS_SCAN_DIR` exactly like mhs2core's
  `_read_program_file()`. No bare `open()` on anything an agent supplied.
- `delete_scan(scan_id)`: gated, confirm pattern.

### 5. Turntable (open, Q2)

The SDK can't drive one, so the turntable is a separate device. Which one is still being
checked; nothing below is decided. Items 1-4 and 7 don't depend on it, and C (manual)
always works as a fallback. Options:

- **A. A stepper turntable on grblHAL (preferred, if it fits).** A rotary axis (e.g. `A`) on the
  existing RP2040 controller. mhs2core derives its axes from the firmware's settings, so an
  `A` axis appears once the firmware is built with 4+ axes (the bench build's axis count
  needs checking). Limits, ownership and `emergency_stop` then apply to it unchanged.
  mhs2revo drives it by being an **MCP client of mhs2core** (spawn it over stdio, call
  `move_axis`, wait for Idle on `.../state`). No new motion code, and no second copy of
  the safety rules.
- **B. Revopoint's own turntable.** As far as this code shows it is controlled from Revo
  Scan / the phone app, probably over Bluetooth. Its protocol isn't in anything reviewed
  here, so this would mean reverse engineering. Not recommended unless it's the hardware
  on hand.
- **C. Manual / free-running turntable.** No control; the agent or operator rotates, and
  angles come from the operator or from registration alone. Works with no extra
  hardware, but gives the weakest merge.

Whatever is chosen, mhs2revo sees it through one small `Turntable` interface
(`rotate_to(deg)`, `stop()`, `state()`). That's deliberate, because there are two real
implementations at once (A or B, and C), which is the bar mhs2core's PLAN sets for
adding an abstraction.

### 6. Turntable scan job

`scan_turntable(views=N, step_deg=360/N, outputs, merge?)`: gated. Above a threshold of
views it needs `confirm=True` (mhs2core's plain-argument confirmation, not elicitation).
The loop: rotate -> wait settled -> capture -> record angle, with progress per view. It
returns a job. `cancel_job` is never gated: it stops the turntable and stops streaming.
It is not an E-stop and is not described as one.

Before item 6, an agent can already do this by hand with both MCP servers (mhs2core
rotates, mhs2revo captures and records the angle it's given). Item 6 moves that loop
server-side so it's atomic, cancellable, and recorded in one manifest.

### 7. Merge views into one object (optional, experimental)

Turning N per-view scans into one mesh is a standard pipeline, and Open3D (an optional
extra, `pip install mhs2revo[merge]`, run as a job) provides every step. The steps, with
the hard part of each:

| Step | What | Difficulty |
|------|------|------------|
| 1. Clean each view | Crop to the depth range / a box around the turntable, remove the turntable plane (RANSAC plane fit), drop outliers | Easy. The POP 2's depth range and ROI settings help at capture time |
| 2. Coarse alignment | With a controlled turntable: rotate each view by its angle about the turntable axis. Without one: feature-based global registration (FPFH + RANSAC) | Easy **if the turntable axis is calibrated** (a one-time scan of a known target). Without a turntable it's the least reliable step |
| 3. Fine alignment | ICP between neighbouring views | Easy for textured, non-symmetric objects. Spheres, cylinders and plain boxes let ICP slide |
| 4. Close the loop | Pose-graph optimization so 360 degrees of small errors don't leave a seam | Moderate; Open3D has it, but it needs tuning |
| 5. Fuse and mesh | Integrate the depth maps into a TSDF volume and extract the surface (a good fit, since we already have depth + intrinsics per view), or Poisson on the merged cloud | Easy to get a mesh; watertight and hole-free is harder |
| 6. Colour / texture | Per-vertex colour from the RGB frames | Vertex colour is easy; a clean texture map is a project of its own |
| 7. Export | PLY / OBJ / STL | Easy |

Overall: a single-ring turntable scan of a well-behaved object is a few hundred lines of
Python and days of work, most of it tuning on real scans. **The effort is in making it
reliable**: the turntable-axis calibration, dark/shiny/symmetric objects, and the
underside (flip the object, scan a second ring, register the two rings: noticeably
harder). Expect it to be below Revo Scan's quality at first. Say plainly that this is
ours, not Revo Scan's, and report fitness/RMSE per view so an agent can judge the result.

Practical note: Open3D wheels lag new Python releases. This machine has Python 3.14, so
check for a wheel first, or use a 3.12 venv for the merge extra.

### 8. Hardware verification

Scripts under `scripts/` that drive the server as a real MCP client (as mhs2core's do),
exit non-zero on failure, and leave the camera stopped and the turntable idle. First:
`smoke` (list, connect, info, capabilities, one capture, PLY sanity), `lamps` (try each
LED/laser ID and record what the model actually does), `scan` (4-view turntable scan).
Results go back into this file.

## Open questions

1. ~~Which camera model?~~ **POP 2** (2026-09-28). Discovery stays runtime, but defaults,
   the lamp/laser checks and bench scripts target the POP 2 first.
2. **Which turntable?** (A grblHAL stepper / B Revopoint's / C manual). Still being
   checked; this decides item 5.
3. Does the agent need the files themselves over MCP, or are paths on the host enough?
   (It affects the size limits in item 4.)
4. Is the multi-view merge (item 7) wanted in mhs2revo, or is per-view PLY + manifest
   enough, with merging done elsewhere (Revo Scan, MeshLab, CloudCompare)?
5. The SDK's network and log-server behavior: checked in item 8 by watching the bridge
   process's connections (no packet capture needed). Then decide whether it's acceptable.
6. Licensing: 3DViewer is GPLv3, and the SDK binaries are Revopoint's. `revo-bridge` lives
   in the GPL fork; mhs2revo only talks to it over a pipe. Confirm that's the intended
   split.
