# CLAUDE.md

Guidance for Claude when working in this repository.

## What this is

`mhs2revo` is an MHS-style MCP server for a Revopoint 3D camera (target: **POP 2**) and,
later, a turntable. It covers discovery, input, control and monitoring of the camera,
plus management of the scan results. It is the sibling of `../mhs2core` (grblHAL motion
control) and follows its design (`../mhs2core/MHS-PROPOSAL.md`).

`PLAN.md` is the living status and roadmap. Check it before starting, and update its
status table and the relevant section when work lands or you learn something
non-obvious. **Nothing here has been run against a real camera yet.**

## Architecture

```
agent -MCP stdio-> server.py -> BridgeLink -JSON lines-> revo-bridge (C++, ../3DViewer/src/csbridge) -> SDK -> camera
```

- **`mhs2revo/bridge_link.py`** is the transport. `BridgeLink` owns the revo-bridge
  subprocess: one request in flight (`_cmd_lock`), replies matched by id (a late reply to
  an abandoned request is dropped, never handed to the next caller), events delivered via
  `on_event`, and restart with backoff when the process exits or a request times out
  (`on_restart`). It knows nothing about MCP. The protocol reference is
  `../3DViewer/src/csbridge/README.md`.
- **`mhs2revo/server.py`** is the MCP side: FastMCP resources and tools, the ownership
  gate, `CameraState` (kept current from replies and bridge events, never polled), and
  subscriptions on `.../state`.
- **`mhs2revo/scans.py`** is `ScanStore`, one directory per scan under `MHS_SCAN_DIR`
  with a `manifest.json`. It also does the path confinement, and summarizes PLY files.
  It has no I/O beyond the filesystem and is unit-tested directly.
- **`mhs2revo/describe.py`** builds the capability manifest and its plain-language
  `description` from facts only. Pure.
- **`mhs2revo/ownership.py`** is `ControlRegistry`, copied from mhs2core.
- **`mhs2revo/fake_bridge.py`** is a stand-in revo-bridge: the same protocol with a
  synthetic camera, which writes real PNG/PLY files. `MHS_REVO_BRIDGE=fake` uses it. It
  proves mhs2revo's logic and nothing about a camera. It reports `sdk_version: "FAKE"`,
  and the server says "SIMULATED" everywhere it describes the camera. **Keep it faithful
  to the real bridge.** When `csbridge` changes (commands, error codes, file names,
  reply fields), change the fake in the same change set, or tests will pass against a
  protocol the real bridge doesn't speak.

## Conventions (from mhs2core; see `../mhs2core/CLAUDE.md` for the reasons)

- Python 3.10+, asyncio, `mcp<2` (FastMCP 1.x API). Windows is the bench OS.
- **Bridge callbacks run in BridgeLink's tasks.** `_on_bridge_event` runs in the reader
  task, so awaiting a bridge request there deadlocks, because the reply is delivered by
  that same task. Schedule follow-up work with `_spawn()`, as the reconnects do.
- **Shutdown must stay graceful.** The lifespan's `link.close()` runs under an anyio
  shield because the server is being cancelled at that point. Without the shield, the
  close was cancelled, the bridge was killed instead of told to `shutdown` (so it never
  stopped streaming or released the camera), and Windows logged unclosed-pipe warnings.
  `test_startup_auto_connects_and_says_simulated` checks that the bridge exits 0.
- Discover capabilities at runtime (`capabilities` from the bridge). Don't hard-code one
  camera model's ranges. If something only works on one model, say so in the code and
  in PLAN.md.
- **Gating:** tools that change the camera or the scans (`connect_camera`,
  `set_property`, `start_stream`, `capture`, `restart_camera`, `delete_scan`) require the
  ownership claim. **Stop paths are never gated** (`stop_stream`, `disconnect_camera`).
  Neither of these is an E-stop, and turntable motion (later) will need a real stop path
  of its own.
- Destructive operations use the plain `confirm=True` argument pattern (`delete_scan`),
  not elicitation.
- **Every host path an agent can name goes through `ScanStore`** (scan ids and file names
  are resolved and required to stay under the root). revo-bridge writes wherever it is
  told, so `capture` only ever hands it `store.scan_dir(scan_id)`.
- Scope honestly. Tool docstrings and the capability description say what is untested
  (the properties with `used_by_3dviewer: false`) and what isn't built (merging, the
  turntable). `verified_on_hardware` in the manifest stays `False` until PLAN item 8
  says otherwise.
- **Verify on the real camera, and say when you couldn't.** `scripts/smoke_test.py`
  drives the server as a real MCP client over stdio. Run it with a real bridge path on
  the bench; with `fake` it only proves mhs2revo.

## Working here

- Setup (Windows): `python -m venv .venv` then `.venv\Scripts\pip install -e ".[dev]"`.
- `pytest` runs everything without hardware (`tests/`; the fake bridge is spawned as a
  real subprocess). CI (`.github/workflows/test.yml`) runs that plus the smoke test
  against the fake, on Linux and Windows.
- Real bridge, no camera needed: `python scripts/smoke_test.py <path-to-revo-bridge.exe>
  --bridge-path C:\Qt\5.15.2\msvc2019_64\bin` checks startup and the discovery path
  against the real C++ bridge.

## Repo boundaries

Commit here only for mhs2revo files. `revo-bridge` and anything else under
`../3DViewer` are commits in that repo. Say which repos a change touches and the order
they land in; a protocol change lands in 3DViewer first.
