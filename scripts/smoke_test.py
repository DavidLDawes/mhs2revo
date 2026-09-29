#!/usr/bin/env python3
"""Drive mhs2revo as a real MCP client would (stdio subprocess), end to end.

    python scripts/smoke_test.py fake                      # the fake bridge, no camera
    python scripts/smoke_test.py <path-to-revo-bridge>     # the real bridge (+ camera)

Options:
    --scan-dir DIR     where scans go (default: a temporary directory, removed after)
    --bridge-path DIR  prepended to the bridge's PATH (Windows: Qt's bin directory)
    --keep             keep the scan this run creates
    --serial S         which camera, if several are attached

With a camera: reads state/info/capabilities/settings, starts streams (Z16Y8Y8 depth
so the IR pair is captured too), captures one view with every output, checks the
manifest and the PLY, then stops streaming. Without a camera (real bridge, nothing
attached): checks the discovery path only - startup, the camera list, capabilities
without a connection - and reports that the capture part was not run.

Exits non-zero on any failure, and leaves the camera stopped and released (the
server's shutdown tells the bridge to stop streaming and disconnect).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

DEV = "device://revo1"


async def run(args) -> int:
    scan_dir = args.scan_dir or tempfile.mkdtemp(prefix="mhs2revo-smoke-")
    env = {
        **os.environ,
        "MHS_REVO_BRIDGE": args.bridge,
        "MHS_SCAN_DIR": scan_dir,
        "MHS_DEVICE_ID": "revo1",
    }
    if args.bridge_path:
        env["MHS_REVO_BRIDGE_PATH"] = args.bridge_path
    if args.serial:
        env["MHS_CAMERA_SERIAL"] = args.serial
    params = StdioServerParameters(command=sys.executable, args=["-m", "mhs2revo.server"], env=env)

    results: dict[str, bool] = {}

    async def read(session, uri):
        return json.loads((await session.read_resource(uri)).contents[0].text)

    async def call(session, tool, **kwargs):
        r = await session.call_tool(tool, kwargs)
        text = r.content[0].text if r.content else ""
        if r.isError:
            raise RuntimeError(f"{tool}: {text}")
        return json.loads(text) if text.startswith("{") else text

    try:
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = sorted(t.name for t in (await session.list_tools()).tools)
                print("tools:", tools)
                results["tools_listed"] = "capture" in tools

                state = await read(session, f"{DEV}/state")
                print("state:", json.dumps(state))
                results["bridge_running"] = state["bridge"] == "running"
                if state["simulated"]:
                    print("NOTE: fake bridge - this checks mhs2revo only, not a camera")

                caps = await read(session, f"{DEV}/capabilities")
                print("capabilities.description:", caps["description"])
                results["capabilities"] = isinstance(caps.get("description"), str) and bool(caps.get("properties"))

                if not state["connected"]:
                    cameras = (await read(session, f"{DEV}/cameras"))["cameras"]
                    print(f"no camera connected ({len(cameras)} visible): {state['last_error']}")
                    results["cameras_listed"] = isinstance(cameras, list)
                    print("capture part NOT run: no camera")
                else:
                    info = await read(session, f"{DEV}/info")
                    print("camera:", json.dumps(info["camera"])[:300])
                    settings = await read(session, f"{DEV}/settings")
                    print("settings:", json.dumps(settings["values"])[:300])
                    print("settings refused:", settings["errors"])
                    results["settings"] = "depth.exposure" in settings["values"]

                    await call(session, "acquire_control")
                    stream = await call(session, "start_stream", depth_format="Z16Y8Y8")
                    print("streams:", stream)
                    try:
                        shot = await call(session, "capture", label="smoke",
                                          outputs=["depth", "ir", "rgb", "ply"], note="smoke_test.py")
                        print("capture:", json.dumps(shot))
                        scan_id = shot["scan_id"]
                        results["capture_files"] = any(f.endswith(".ply") for f in shot["files"])
                        manifest = await read(session, f"{DEV}/scans/{scan_id}")
                        results["manifest"] = len(manifest["views"]) == 1
                        ply = await read(session, f"{DEV}/scans/{scan_id}/files/{shot['view']}.ply")
                        print("ply:", json.dumps(ply.get("ply")))
                        results["ply_points"] = ply.get("ply", {}).get("vertices", 0) > 0
                        if not args.keep:
                            await call(session, "delete_scan", scan_id=scan_id, confirm=True)
                    finally:
                        stopped = await call(session, "stop_stream")
                        results["stopped"] = bool(stopped.get("was_streaming"))
                        await call(session, "release_control")
    finally:
        if not args.scan_dir and not args.keep:
            shutil.rmtree(scan_dir, ignore_errors=True)

    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    ok = all(results.values())
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("bridge", help='"fake", or the path to revo-bridge')
    p.add_argument("--scan-dir")
    p.add_argument("--bridge-path")
    p.add_argument("--serial")
    p.add_argument("--keep", action="store_true")
    return asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
