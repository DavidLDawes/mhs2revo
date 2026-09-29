# CLAUDE.md

Guidance for Claude when working in this repository.

## What this is

`mhs2revo` is (to be) an MHS-style MCP server for a Revopoint 3D scanner plus a turntable:
discovery, input, control and monitoring of the camera, and management of the scan
results (point clouds, and possibly merged 3D objects). It is the sibling of
`../mhs2core` (grblHAL motion control) and follows its design (`../mhs2core/MHS-PROPOSAL.md`).

**No code exists yet.** `PLAN.md` holds the source-review findings, the architecture
decision, the phased plan, and the open questions. Read it before starting, and keep it
current (status table + the relevant section) as work lands.

## Where the device knowledge lives

- `../3DViewer` (fork of Revopoint/3DViewer) is the device-side reference and will host
  `revo-bridge`, the C++ helper that talks to the camera SDK. Read `../3DViewer/CLAUDE.md`.
- The camera's contract is the SDK headers in `../3DViewer/thirdparty/3DCamera/include`
  (`hpp/Types.hpp` for property IDs, error codes, camera types). Look numbers up there,
  never from memory.
- The SDK has **no turntable support**. The turntable is a separate device (PLAN item 5).

## Conventions (inherited from mhs2core; see `../mhs2core/CLAUDE.md` for the reasons)

- Python 3.10+, asyncio, `mcp<2` (FastMCP 1.x API). Windows is the bench OS.
- Split transport from MCP: `bridge_link.py` knows nothing about MCP; `server.py` holds
  the resources/tools. Pure parsing/validation stays synchronous and unit-tested.
- Anything that writes to the bridge consumes its own reply; one request in flight.
- Discover capabilities at runtime (`getStreamInfos`, `getPropertyRange`, ...). Don't
  hard-code one camera model's ranges. If something only works on one model, say so in
  the code and in PLAN.md.
- Gate what changes the device (settings, lamps/laser, streaming start, turntable motion,
  deleting scans) behind the ownership claim. **Never gate stop/cancel paths.** A cancel
  is not an E-stop; don't describe it as one.
- Big or destructive operations use the plain `confirm=True` argument pattern, not
  elicitation.
- Every host file an agent names is confined to `MHS_SCAN_DIR` (resolve symlinks, require
  the result to be under the root). Never a bare `open(user_supplied_path)`.
- Scope honestly: resources and tool docstrings say what is untested (e.g. LED/laser IDs
  per model) or not implemented.
- **Verify on the real camera, and say when you couldn't.** The fake bridge and CI prove
  this project's own logic, not the device's behavior.

## Repo boundaries

Commit here only for mhs2revo files. `revo-bridge` and anything under `../3DViewer` are
commits in that repo. Say which repos a change touches and in what order they land.
