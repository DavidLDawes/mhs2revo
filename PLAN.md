# mhs2revo: status and plan

`mhs2revo` is an MHS-style MCP server for a Revopoint 3D scanner (binocular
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
| 1 | `revo-bridge`: C++ helper over the SDK, JSON lines on stdio | **Built, not yet run on a camera** (2026-09-28; 3DViewer PR #2, reaching `master` via PR #3) |
| 2 | mhs2revo skeleton: package, `BridgeLink` transport, fake bridge, CI | **Done 2026-09-28**. Tested against the fake bridge and against the real bridge with no camera |
| 3 | Discovery + input + camera control resources/tools | **Done 2026-09-28, not yet run on a camera** |
| 4 | Captures; result files and their manifest | **Done 2026-09-28, not yet run on a camera** (capture is synchronous, not a job; see item 4) |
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

### 2-4. The server (done 2026-09-28)

What exists is described in `CLAUDE.md` (architecture) and `README.md` (resources, tools,
configuration). How it has been checked:

- `pytest` (51 tests) covers `ScanStore` confinement and manifests, the capability
  description, ownership, and `BridgeLink` against the fake bridge as a real subprocess:
  framing, error replies, events, a crashing bridge, a hung request (timeout, then
  restart), protocol mismatch, a missing executable. It also runs the whole server
  through an in-memory MCP session: capture into scans, file resources, confinement,
  gating (stop paths stay ungated), delete confirmation, unplug and replug, bridge
  crash and reconnect, and graceful shutdown.
- `scripts/smoke_test.py` drives the server over real stdio. It passes against the fake,
  and **against the real revo-bridge with no camera attached** (startup, discovery, the
  no-camera path, shutdown), which checks the Python <-> C++ framing for real.
- CI runs both on Linux and Windows. Nothing has touched a camera.

Decisions and changes from the original plan:

- **`capture` is synchronous, not a job.** One capture is bounded (timeout <= 60 s, plus
  a margin), so it returns its result directly. Jobs, with progress and cancel, arrive
  with the multi-view scan (item 6), where they're needed.
- **`.../state` is event-driven, not polled.** It is updated from tool replies, bridge
  events (hot-plug, alarm) and bridge restarts. Nothing polls the camera, so there's no
  live temperature in `state`; read `.../settings/cpu_temperature` for that.
- **Automatic reconnect** at startup (`MHS_AUTO_CONNECT`), when a camera reappears, and
  after a bridge restart. **Streams are not restarted automatically**, so an agent sees
  `streaming: false` and decides for itself. `disconnect_camera` turns auto-reconnect off
  until the next `connect_camera`.
- **File access:** `.../files/{name}` returns facts (host path, sha256, and PLY point
  count and bounding box); `.../content` returns the bytes only up to
  `MHS_INLINE_MAX_BYTES` (4 MB by default). A full-resolution PLY is read from the host
  path instead. This answers Q3 for now.
- **The fake bridge ships in the package** (`MHS_REVO_BRIDGE=fake`), so the MCP surface
  can be tried with no hardware. Everything it produces is marked SIMULATED.
- Two bugs were found and fixed during the work. On shutdown the lifespan's close was
  being cancelled, so the bridge was killed rather than told to stop streaming and
  release the camera; it now runs under an anyio shield, and a test checks the bridge
  exits 0. The other was unclosed pipe transports after a kill on Windows.

Still open here: `verified_on_hardware` is hard-coded `False` in the manifest until item 8.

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
3. ~~Does the agent need the files over MCP, or are host paths enough?~~ Both for now:
   bytes up to `MHS_INLINE_MAX_BYTES`, host paths for anything bigger (items 2-4).
4. Is the multi-view merge (item 7) wanted in mhs2revo, or is per-view PLY + manifest
   enough, with merging done elsewhere (Revo Scan, MeshLab, CloudCompare)?
5. The SDK's network and log-server behavior: checked in item 8 by watching the bridge
   process's connections (no packet capture needed). Then decide whether it's acceptable.
6. Licensing: 3DViewer is GPLv3, and the SDK binaries are Revopoint's. `revo-bridge` lives
   in the GPL fork; mhs2revo only talks to it over a pipe. Confirm that's the intended
   split.
